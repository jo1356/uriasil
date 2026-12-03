"""
국토교통부 아파트 실거래가 — 수집·캐시·정제·차트 생성
"""

from __future__ import annotations

import json
import re
import time
import xml.etree.ElementTree as ET
import os
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Callable, Literal

import pandas as pd
import requests

import config

API_URL = (
    "http://apis.data.go.kr/1613000/RTMSDataSvcAptTradeDev/"
    "getRTMSDataSvcAptTradeDev"
)
PLACEHOLDER_KEY = "여기에_발급받은_API_인증키를_입력하세요"
PYEONG_FROM_M2 = 0.3025
API_SLEEP_SEC = 0.35
API_REQUEST_TIMEOUT = 15
API_MAX_RETRIES = 3
API_MAX_PAGES = 200

BASE_DIR = Path(__file__).resolve().parent
SALE_CACHE_CSV = BASE_DIR / "sales_data.csv"
LEGACY_SALE_CACHE_CSV = BASE_DIR / "all_combined_data.csv"
CACHE_CSV = SALE_CACHE_CSV
CRAWL_VERSION_FILE = BASE_DIR / ".crawl_data_version"
SLOT_MANIFEST_FILE = BASE_DIR / "crawl_slots.json"
CacheKind = Literal["sale", "rent"]

TRANSACTION_TYPE_SALE = "매매"
TRANSACTION_TYPE_RENT = "전월세"

FIELD_MAP = {
    "aptNm": "아파트",
    "아파트": "아파트",
    "dealAmount": "거래금액(만원)",
    "거래금액": "거래금액(만원)",
    "dealYear": "계약년",
    "년": "계약년",
    "dealMonth": "계약월",
    "월": "계약월",
    "dealDay": "계약일",
    "일": "계약일",
    "excluUseAr": "전용면적(㎡)",
    "전용면적": "전용면적(㎡)",
    "floor": "층",
    "층": "층",
    "buildYear": "건축년도",
    "건축년도": "건축년도",
    "umdNm": "법정동",
    "법정동": "법정동",
    "jibun": "지번",
    "지번": "지번",
    "roadNm": "도로명",
    "도로명": "도로명",
    "sggCd": "지역코드",
    "지역코드": "지역코드",
}

# 허용 평형 (그 외 32·43·49평 등은 모두 제외)
ALLOWED_PYEONG_GROUPS = ["24평형", "34평형"]

# UI 평형 문자열 ↔ 내부 평형그룹
PYEONG_STRING_TO_GROUP: dict[str, str] = {
    "24평": "24평형",
    "34평": "34평형",
    "31평": "24평형",
    "44평": "34평형",
    "27평": "24평형",
    "29평": "34평형",
    "22평": "24평형",
    "35평": "34평형",
    "25평": "24평형",
    "32평": "34평형",
}
# UI 평형 문자열 허용 목록 — 단지별 면적 규칙(CUSTOM_AREA_COMPLEXES)의 표기 포함
ALLOWED_DISPLAY_PYEONG = frozenset(PYEONG_STRING_TO_GROUP.keys()) | frozenset(
    str(rule[3])
    for complex_ in getattr(config, "CUSTOM_AREA_COMPLEXES", []) or []
    for rule in complex_.get("rules", [])
)

# 초정밀 전용면적(㎡) 구간 — [min, max) 만 허용, 그 외 전부 삭제
# 24평형: 59㎡ 내외 | 34평형: 84㎡ 내외 (32평 70~74㎡ 등 완전 차단)
AREA_M2_STRICT_RULES: list[tuple[str, float, float]] = [
    ("24평형", 57.0, 63.0),
    ("34평형", 82.0, 87.0),
]

TargetDict = dict[str, str | bool]
# 국토부 API 정상 코드 (03 = 데이터 없음 — 정상 빈 결과)
API_OK_RESULT_CODES = ("00", "000", "03")


class ApiFetchError(RuntimeError):
    """국토부 API 조회 실패 — 해당 (지역×월)은 기존 데이터를 지우지 않고 실패로 기록."""


def record_slot_result(kind_label: str, slot: tuple[str, str], error: object = None) -> None:
    """진행 상태 파일에 슬롯 성공·실패 기록 (UI 성공/실패 개수·실패 목록). 기록 실패는 수집에 영향 없음."""
    try:
        from update_status import record_slot_result as _record

        _record(kind_label, slot[0], slot[1], error=None if error is None else str(error))
    except Exception:
        pass
ProgressCallback = Callable[[float, str], None] | None

_GAEPO_WOOSUNG_APT_RE = re.compile(
    str(getattr(config, "GAEPO_WOOSUNG_APT_REGEX", r"개포\s*우성\s*[12]|개포우성\s*[12]차?")),
    re.IGNORECASE,
)
_SINHYUNDAI_APT_RE = re.compile(
    str(getattr(config, "SINHYUNDAI_APT_REGEX", r"신현대(?:9|11|12)?|현대\s*(?:9|11|12)\s*차?")),
    re.IGNORECASE,
)
_DH_BANGBAE_APT_RE = re.compile(
    str(getattr(config, "DH_BANGBAE_APT_REGEX", r"^디에이치\s*방배$|^디에이치방배$|^디에이치$")),
    re.IGNORECASE,
)


def _dong_matches(dong: str, allowed: str | list[str]) -> bool:
    d = str(dong)
    items = [allowed] if isinstance(allowed, str) else list(allowed)
    return any(str(item) in d for item in items if str(item).strip())


def _as_list(value) -> list[str]:
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if str(v).strip()]
    return [str(value).strip()]


def _safe_str(value: object, default: str = "") -> str:
    """NaN/None/비문자 → 안전한 str (매칭·contains 전처리용)."""
    if value is None:
        return default
    try:
        if pd.isna(value):
            return default
    except (TypeError, ValueError):
        pass
    text = str(value).strip()
    if text.lower() in ("nan", "none", "<na>", "nat"):
        return default
    return text


def _log_row_parse_error(context: str, exc: Exception) -> None:
    print(f"Error parsing row ({context}): {exc}")


def _log_api_fetch_error(context: str, exc: Exception) -> None:
    print(f"Error fetching API ({context}): {exc}")


def _safe_parse_int(value: object) -> int | None:
    try:
        text = str(value or "").strip()
        if not text:
            return None
        return int(text)
    except (TypeError, ValueError):
        return None


def _requests_get_with_retries(
    url: str,
    params: dict[str, object],
    *,
    context: str,
) -> requests.Response | None:
    """requests.get — timeout·최대 3회 재시도 후 None."""
    for attempt in range(1, API_MAX_RETRIES + 1):
        try:
            response = requests.get(
                url,
                params=params,
                timeout=API_REQUEST_TIMEOUT,
            )
            response.raise_for_status()
            return response
        except Exception as exc:
            _log_api_fetch_error(f"{context} (attempt {attempt}/{API_MAX_RETRIES})", exc)
            if attempt >= API_MAX_RETRIES:
                return None
            time.sleep(min(attempt, 3))
    return None


def _parse_api_xml_root(content: bytes | None, *, context: str) -> ET.Element | None:
    """API XML 본문 파싱 — 실패 시 None."""
    if not content:
        return None
    try:
        return ET.fromstring(content)
    except Exception as exc:
        _log_api_fetch_error(f"XML parse {context}", exc)
        return None


def _safe_assign_pyeong_group_for_row(
    row: pd.Series | dict[str, object],
    targets: list[TargetDict] | None = None,
) -> str | None:
    """DataFrame 행 → 평형그룹. 오류 시 None 반환(수집 계속)."""
    try:
        getter = row.get if hasattr(row, "get") else lambda k, d="": row[k]  # type: ignore[index]
        dong = _safe_str(getter("법정동", ""))
        apt = _safe_str(getter("아파트", ""))
        m2 = _parse_area_m2(getter("전용면적(㎡)", None))
        if m2 is None:
            return None
        if targets is None:
            targets = parse_targets(getattr(config, "TARGET_APARTMENTS", []))
        return assign_pyeong_group_for_cache(
            m2,
            dong=dong,
            apt=apt,
            targets=targets,
        )
    except Exception as exc:
        _log_row_parse_error("assign_pyeong", exc)
        return None


def parse_targets(raw: object) -> list[TargetDict]:
    if not isinstance(raw, (list, tuple)) or not raw:
        return []
    targets: list[TargetDict] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        dong = str(item.get("dong", "")).strip()
        name = str(item.get("name", "")).strip()
        label = str(item.get("label", "")).strip() or name
        exact_name = bool(item.get("exact_name"))
        match_all_sinhyundai = bool(item.get("match_all_sinhyundai"))
        match_all_gaepo_woosung = bool(item.get("match_all_gaepo_woosung"))
        if dong and name:
            entry: TargetDict = {"dong": dong, "name": name, "label": label}
            if exact_name:
                entry["exact_name"] = True
            if match_all_sinhyundai:
                entry["match_all_sinhyundai"] = True
            if match_all_gaepo_woosung:
                entry["match_all_gaepo_woosung"] = True
            targets.append(entry)
    return targets


def target_label(target: TargetDict) -> str:
    return f"{target['dong']} · {target['name']}"


def parse_target_pyeong(raw: object) -> list[str] | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        value = raw.strip()
        return [value] if value else None
    if isinstance(raw, (list, tuple)):
        groups = [str(v).strip() for v in raw if str(v).strip()]
        return groups or None
    return None


def all_pyeong_labels() -> list[str]:
    return ALLOWED_PYEONG_GROUPS.copy()


def _area_in_range(m2: float, lo: float, hi: float, *, inclusive_max: bool) -> bool:
    if inclusive_max:
        return lo <= m2 <= hi
    return lo <= m2 < hi


def is_area_in_collection_whitelist(
    area_m2: float,
    *,
    dong: str = "",
    apt: str = "",
) -> bool:
    """수집 단계 면적 whitelist — 일반 59/84㎡ + 개포우성 127㎡ + 신현대 107㎡."""
    m2 = _parse_area_m2(area_m2)
    if m2 is None:
        return False
    dong_s = _safe_str(dong)
    apt_s = _safe_str(apt)

    if is_gaepo_woosung_apartment(dong_s, apt_s):
        return assign_gaepo_woosung_pyeong_group(m2) is not None
    if is_sinhyundai_apartment(dong_s, apt_s):
        return assign_sinhyundai_pyeong_group(m2) is not None
    if is_sambu_apartment(dong_s, apt_s):
        return assign_sambu_pyeong_group(m2) is not None
    if is_jamsil_jugong5_apartment(dong_s, apt_s):
        return assign_jamsil_jugong5_pyeong_group(m2) is not None
    if is_sinbanpo2_apartment(dong_s, apt_s):
        return assign_sinbanpo2_pyeong_group(m2) is not None
    if is_dh_bangbae_apartment(dong_s, apt_s):
        return assign_dh_bangbae_pyeong_group(m2) is not None
    if is_leadersone_apartment(dong_s, apt_s):
        return assign_leadersone_pyeong_group(m2) is not None
    custom = custom_area_complex(dong_s, apt_s)
    if custom:
        return match_custom_area_rule(custom, m2) is not None

    for rule in getattr(config, "COLLECTION_AREA_WHITELIST", []):
        if rule.get("kind") != "standard":
            continue
        lo = float(rule["min_m2"])
        hi = float(rule["max_m2"])
        if _area_in_range(m2, lo, hi, inclusive_max=bool(rule.get("inclusive_max"))):
            return True
    return False


def display_pyeong_for_apartment(apt_name: str, pyeong_group: str) -> str:
    """UI 표시용 평형 — 평형그룹(24/34평형)은 그대로 두고 표시명만 반환."""
    apt = str(apt_name or "").strip()
    pg = str(pyeong_group or "").strip()
    gw = str(getattr(config, "GAEPO_WOOSUNG_LABEL", "개포우성 1,2차"))
    if gw in apt:
        return str(getattr(config, "GAEPO_WOOSUNG_PYEONG_DISPLAY", {}).get(pg, pg))
    sh = str(getattr(config, "SINHYUNDAI_LABEL", "신현대"))
    if sh in apt:
        return str(getattr(config, "SINHYUNDAI_PYEONG_DISPLAY", {}).get(pg, pg))
    sb2 = str(getattr(config, "SINBANPO2_LABEL", "신반포2차"))
    sb_name = str(getattr(config, "SINBANPO2_APT_NAME", "신반포2"))
    if sb2 in apt or apt == sb_name:
        return str(getattr(config, "SINBANPO2_PYEONG_DISPLAY", {}).get(pg, pg))
    j5 = str(getattr(config, "JAMSIL_JUGONG5_LABEL", "잠실주공5단지"))
    j5_name = str(getattr(config, "JAMSIL_JUGONG5_APT_NAME", "주공아파트 5단지"))
    if j5 in apt or j5_name in apt:
        return str(getattr(config, "JAMSIL_JUGONG5_PYEONG_DISPLAY", {}).get(pg, pg))
    sambu = str(getattr(config, "SAMBU_APT_NAME", "삼부"))
    if sambu in apt:
        return str(getattr(config, "SAMBU_PYEONG_DISPLAY", {}).get(pg, pg))
    dh_label = str(getattr(config, "DH_BANGBAE_LABEL", "디에이치 방배"))
    dh_name = str(getattr(config, "DH_BANGBAE_APT_NAME", "디에이치방배"))
    if dh_label in apt or apt == dh_name:
        return str(getattr(config, "DH_BANGBAE_PYEONG_DISPLAY", {}).get(pg, pg))
    return pg


def calc_pyeong_from_m2(area_m2: float) -> float | None:
    """전용면적(㎡) → 평 (×0.3025)"""
    if pd.isna(area_m2) or area_m2 <= 0:
        return None
    return float(area_m2) * PYEONG_FROM_M2


def is_sambu_apartment(dong: str, apt: str) -> bool:
    """여의도동 삼부 단지 여부 (국토부 API 명칭 '삼부')."""
    sambu_dong = str(getattr(config, "SAMBU_DONG", "여의도동"))
    sambu_name = str(getattr(config, "SAMBU_APT_NAME", "삼부"))
    return sambu_dong in str(dong) and str(apt).strip() == sambu_name


def get_sambu_area_rules() -> list[tuple[str, float, float]]:
    raw = getattr(
        config,
        "SAMBU_AREA_RULES",
        [("24평형", 77.0, 78.0), ("34평형", 92.0, 93.0)],
    )
    return [(str(label), float(lo), float(hi)) for label, lo, hi in raw]


def assign_sambu_pyeong_group(area_m2: float) -> str | None:
    """삼부 전용: 77㎡대→24평형, 92㎡대→34평형, 그 외 제외."""
    if area_m2 is None or pd.isna(area_m2):
        return None
    m2 = float(area_m2)
    for label, lo, hi in get_sambu_area_rules():
        if lo <= m2 < hi:
            return label
    return None


def normalize_apartment_name_key(name: str) -> str:
    """아파트명 비교용 — 공백 제거."""
    return re.sub(r"\s+", "", str(name or "").strip())


def is_jamsil_jugong5_apartment(dong: str, apt: str) -> bool:
    """잠실동 잠실주공5단지 — API·표시명·띄어쓰기 변형 통합."""
    j_dong = str(getattr(config, "JAMSIL_JUGONG5_DONG", "잠실동"))
    if j_dong not in str(dong):
        return False
    a = normalize_apartment_name_key(apt)
    if not a:
        return False
    api_key = normalize_apartment_name_key(
        getattr(config, "JAMSIL_JUGONG5_APT_NAME", "주공아파트 5단지")
    )
    label_key = normalize_apartment_name_key(
        getattr(config, "JAMSIL_JUGONG5_LABEL", "잠실주공5단지")
    )
    if a in (api_key, label_key):
        return True
    if "잠실주공5" in a:
        return True
    if "주공아파트5단지" in a or a == "주공아파트5단지":
        return True
    if "잠실" in a and "주공" in a and "5" in a:
        return True
    return False


def get_jamsil_jugong5_area_rules() -> list[tuple[str, float, float]]:
    raw = getattr(
        config,
        "JAMSIL_JUGONG5_AREA_RULES",
        [("34평형", 76.0, 77.0)],
    )
    return [(str(label), float(lo), float(hi)) for label, lo, hi in raw]


def assign_jamsil_jugong5_pyeong_group(area_m2: float) -> str | None:
    """잠실주공5 전용: 76㎡대만 34평형, 그 외(81·82㎡ 등) 제외."""
    if area_m2 is None or pd.isna(area_m2):
        return None
    m2 = float(area_m2)
    for label, lo, hi in get_jamsil_jugong5_area_rules():
        if lo <= m2 < hi:
            return label
    return None


def resolve_apt_for_pyeong_rules(
    row: pd.Series | dict,
    *,
    apt_col: str = "아파트",
    target_col: str = "타겟명",
) -> str:
    """평형 분류용 API 단지명 — 아파트 컬럼 우선, 없으면 타겟 표시명."""
    if isinstance(row, dict):
        api_name = str(row.get(apt_col, "") or "").strip()
        display = str(row.get(target_col, "") or "").strip()
        dong_s = _safe_str(row.get("법정동", ""))
    else:
        api_name = str(row.get(apt_col, "") or "").strip()
        display = str(row.get(target_col, "") or "").strip()
        dong_s = _safe_str(row.get("법정동", ""))
    j5_name = str(getattr(config, "JAMSIL_JUGONG5_APT_NAME", "주공아파트 5단지"))
    if is_jamsil_jugong5_apartment(dong_s, api_name or display):
        return j5_name
    if api_name:
        return api_name
    sb_label = str(getattr(config, "SINBANPO2_LABEL", "신반포2차"))
    sb_name = str(getattr(config, "SINBANPO2_APT_NAME", "신반포2"))
    if display == sb_label:
        return sb_name
    dh_label = str(getattr(config, "DH_BANGBAE_LABEL", "디에이치 방배"))
    dh_name = str(getattr(config, "DH_BANGBAE_APT_NAME", "디에이치방배"))
    if display == dh_label:
        return dh_name
    gw_label = str(getattr(config, "GAEPO_WOOSUNG_LABEL", "개포우성 1,2차"))
    if display == gw_label:
        return api_name or gw_label
    sh_label = str(getattr(config, "SINHYUNDAI_LABEL", "신현대"))
    if display == sh_label:
        return api_name or sh_label
    j5_label = str(getattr(config, "JAMSIL_JUGONG5_LABEL", "잠실주공5단지"))
    if display == j5_label:
        return j5_name
    return display


def is_sinbanpo2_apartment(dong: str, apt: str) -> bool:
    """잠원동 신반포2(차) — API 명칭 '신반포2' 또는 표시명 '신반포2차'."""
    sb_dong = str(getattr(config, "SINBANPO2_DONG", "잠원동"))
    sb_name = str(getattr(config, "SINBANPO2_APT_NAME", "신반포2"))
    sb_label = str(getattr(config, "SINBANPO2_LABEL", "신반포2차"))
    apt_s = str(apt).strip()
    if sb_dong not in str(dong):
        return False
    return apt_s in (sb_name, sb_label)


def get_sinbanpo2_area_rules() -> list[tuple[str, float, float]]:
    raw = getattr(
        config,
        "SINBANPO2_AREA_RULES",
        [("24평형", 68.0, 69.0), ("34평형", 107.0, 108.0)],
    )
    return [(str(label), float(lo), float(hi)) for label, lo, hi in raw]


def assign_sinbanpo2_pyeong_group(area_m2: float) -> str | None:
    """신반포2차 전용: 68㎡대→24평형(22평), 107㎡대→34평형(35평), 그 외 제외."""
    if area_m2 is None or pd.isna(area_m2):
        return None
    m2 = float(area_m2)
    for label, lo, hi in get_sinbanpo2_area_rules():
        if lo <= m2 <= hi:
            return label
    return None


def is_dh_bangbae_apartment(dong: str, apt: str) -> bool:
    """서초구 방배동 디에이치 방배 — API 명칭 디에이치방배·디에이치 등."""
    dh_dong = str(getattr(config, "DH_BANGBAE_DONG", "방배동"))
    if dh_dong not in str(dong):
        return False
    apt_text = _safe_str(apt)
    if not apt_text:
        return False
    dh_label = str(getattr(config, "DH_BANGBAE_LABEL", "디에이치 방배"))
    dh_name = str(getattr(config, "DH_BANGBAE_APT_NAME", "디에이치방배"))
    apt_norm = re.sub(r"\s+", "", apt_text)
    if apt_norm in (
        re.sub(r"\s+", "", dh_label),
        re.sub(r"\s+", "", dh_name),
    ):
        return True
    if _DH_BANGBAE_APT_RE.search(apt_text):
        return True
    return False


def get_dh_bangbae_area_rules() -> list[tuple[str, float, float]]:
    raw = getattr(
        config,
        "DH_BANGBAE_AREA_RULES",
        [("24평형", 57.0, 63.0), ("34평형", 82.0, 87.0)],
    )
    return [(str(label), float(lo), float(hi)) for label, lo, hi in raw]


def assign_dh_bangbae_pyeong_group(area_m2: float) -> str | None:
    """디에이치 방배: 57~63㎡→24평형(25평), 82~87㎡→34평형(32평)."""
    if area_m2 is None or pd.isna(area_m2):
        return None
    m2 = float(area_m2)
    for label, lo, hi in get_dh_bangbae_area_rules():
        if lo <= m2 < hi:
            return label
    return None


def is_gaepo_woosung_apartment(dong: str, apt: str) -> bool:
    """개포우성 1·2차 — API: 개포우성1/2, 개포 우성 1 등, 법정동 대치동·개포동."""
    try:
        dongs = getattr(config, "GAEPO_WOOSUNG_DONGS", None)
        if dongs is None:
            dongs = [str(getattr(config, "GAEPO_WOOSUNG_DONG", "개포동"))]
        dong_s = _safe_str(dong)
        if not _dong_matches(dong_s, dongs):
            return False
        apt_text = _safe_str(apt)
        if not apt_text:
            return False
        apt_norm = re.sub(r"\s+", "", apt_text)
        gw_label = str(getattr(config, "GAEPO_WOOSUNG_LABEL", "개포우성 1,2차"))
        if apt_norm == gw_label.replace(" ", ""):
            return True
        if _GAEPO_WOOSUNG_APT_RE.search(apt_text):
            return True
        return "개포우성" in apt_norm
    except Exception:
        return False


def get_gaepo_woosung_area_rules() -> list[tuple[str, float, float]]:
    raw = getattr(
        config,
        "GAEPO_WOOSUNG_AREA_RULES",
        [("24평형", 84.0, 85.0), ("34평형", 127.0, 129.0)],
    )
    return [(str(label), float(lo), float(hi)) for label, lo, hi in raw]


def assign_gaepo_woosung_pyeong_group(area_m2: float) -> str | None:
    """개포우성 1,2차: 84~85㎡→24평형(31평 UI), 127~129㎡→34평형(44평 UI)."""
    m2 = _parse_area_m2(area_m2)
    if m2 is None:
        return None
    for label, lo, hi in get_gaepo_woosung_area_rules():
        if lo <= m2 <= hi:
            return label
    return None


def is_sinhyundai_apartment(dong: str, apt: str) -> bool:
    """압구정동 신현대·현대9/11/12차(띄어쓰기·신현대9차 등 API 명칭 포함)."""
    try:
        sh_dong = str(getattr(config, "SINHYUNDAI_DONG", "압구정동"))
        dong_s = _safe_str(dong)
        if sh_dong not in dong_s:
            return False
        apt_text = _safe_str(apt)
        if not apt_text:
            return False
        if apt_text == "신현대":
            return True
        if _SINHYUNDAI_APT_RE.search(apt_text):
            return True
        apt_norm = re.sub(r"\s+", "", apt_text)
        for n in (9, 11, 12):
            if apt_norm.startswith(f"신현대{n}차") or apt_norm.startswith(f"현대{n}차"):
                return True
        return False
    except Exception:
        return False


def get_sinhyundai_area_rules() -> list[tuple[str, float, float]]:
    raw = getattr(
        config,
        "SINHYUNDAI_AREA_RULES",
        [("34평형", 107.0, 109.0)],
    )
    return [(str(label), float(lo), float(hi)) for label, lo, hi in raw]


def assign_sinhyundai_pyeong_group(area_m2: float) -> str | None:
    """신현대: 107~109㎡→34평형(34평 UI)만."""
    m2 = _parse_area_m2(area_m2)
    if m2 is None:
        return None
    for label, lo, hi in get_sinhyundai_area_rules():
        if lo <= m2 <= hi:
            return label
    return None


def is_leadersone_apartment(dong: str, apt: str) -> bool:
    """서초구 서초동 래미안 리더스원 — API 명칭 '래미안 리더스원'."""
    lo_dong = str(getattr(config, "LEADERSONE_DONG", "서초동"))
    if lo_dong not in str(dong):
        return False
    lo_name = str(getattr(config, "LEADERSONE_APT_NAME", "리더스원"))
    return lo_name in re.sub(r"\s+", "", _safe_str(apt))


def get_leadersone_area_rules() -> list[tuple[str, float, float, str]]:
    raw = getattr(
        config,
        "LEADERSONE_AREA_RULES",
        [("24평형", 57.0, 63.0, "24평"), ("24평형", 74.0, 76.0, "29평"), ("34평형", 82.0, 87.0, "34평")],
    )
    return [(str(label), float(lo), float(hi), str(disp)) for label, lo, hi, disp in raw]


def _match_leadersone_rule(area_m2: float) -> tuple[str, str] | None:
    """리더스원: 57~63㎡→24평형(24평), 74㎡대→24평형(29평), 82~87㎡→34평형(34평)."""
    m2 = _parse_area_m2(area_m2)
    if m2 is None:
        return None
    for label, lo, hi, disp in get_leadersone_area_rules():
        if lo <= m2 < hi:
            return label, disp
    return None


def custom_area_complex(dong: str, apt: str) -> dict | None:
    """CUSTOM_AREA_COMPLEXES 단지 판별 — 법정동 포함 + 단지명(공백 무시) 정확 일치."""
    apt_norm = re.sub(r"\s+", "", _safe_str(apt))
    if not apt_norm:
        return None
    for complex_ in getattr(config, "CUSTOM_AREA_COMPLEXES", []) or []:
        if str(complex_.get("dong", "")) not in str(dong):
            continue
        names = [*complex_.get("api_names", []), complex_.get("label", "")]
        if apt_norm in {re.sub(r"\s+", "", str(n)) for n in names if n}:
            return complex_
    return None


def match_custom_area_rule(complex_: dict, area_m2: float) -> tuple[str, str] | None:
    """(내부 평형그룹, UI 표기) — 규칙 밖 면적은 None."""
    m2 = _parse_area_m2(area_m2)
    if m2 is None:
        return None
    for group, lo, hi, disp in complex_.get("rules", []):
        if float(lo) <= m2 < float(hi):
            return str(group), str(disp)
    return None


def assign_leadersone_pyeong_group(area_m2: float) -> str | None:
    rule = _match_leadersone_rule(area_m2)
    return rule[0] if rule else None


def area_m2_to_pyeong_string(
    area_m2: float,
    *,
    dong: str = "",
    apt: str = "",
) -> str | None:
    """
    전용면적(㎡) → UI 평형 문자열 ('24평', '34평', '44평' 등).
    개포우성 127~129㎡ → '44평', 신현대 107~109㎡ → '34평' 명시 매핑.
    """
    m2 = _parse_area_m2(area_m2)
    if m2 is None:
        return None
    dong_s = _safe_str(dong)
    apt_s = _safe_str(apt)
    display_apt = apt_s or dong_s

    if is_gaepo_woosung_apartment(dong_s, apt_s):
        if 84.0 <= m2 <= 85.0:
            return "31평"
        if 127.0 <= m2 <= 129.0:
            return "44평"
        return None

    if is_sinhyundai_apartment(dong_s, apt_s):
        if 107.0 <= m2 <= 109.0:
            return "34평"
        return None

    if is_sambu_apartment(dong_s, apt_s):
        group = assign_sambu_pyeong_group(m2)
        return display_pyeong_for_apartment(display_apt, group) if group else None
    if is_jamsil_jugong5_apartment(dong_s, apt_s):
        group = assign_jamsil_jugong5_pyeong_group(m2)
        return display_pyeong_for_apartment(display_apt, group) if group else None
    if is_sinbanpo2_apartment(dong_s, apt_s):
        group = assign_sinbanpo2_pyeong_group(m2)
        return display_pyeong_for_apartment(display_apt, group) if group else None
    if is_dh_bangbae_apartment(dong_s, apt_s):
        group = assign_dh_bangbae_pyeong_group(m2)
        return display_pyeong_for_apartment(display_apt, group) if group else None
    if is_leadersone_apartment(dong_s, apt_s):
        rule = _match_leadersone_rule(m2)
        return rule[1] if rule else None
    custom = custom_area_complex(dong_s, apt_s)
    if custom:
        rule = match_custom_area_rule(custom, m2)
        return rule[1] if rule else None

    if 57.0 <= m2 < 63.0:
        return "24평"
    if 82.0 <= m2 < 87.0:
        return "34평"
    return None


def pyeong_string_to_group(display_pyeong: str) -> str | None:
    return PYEONG_STRING_TO_GROUP.get(str(display_pyeong or "").strip())


def _group_for_display_pyeong(
    display_pyeong: str,
    area_m2: float,
    *,
    dong: str = "",
    apt: str = "",
) -> str | None:
    """UI 평형 문자열 → 평형그룹. 리더스원 29평은 삼부 29평(34평형)과 달리 24평형."""
    if is_leadersone_apartment(dong, apt):
        return assign_leadersone_pyeong_group(area_m2)
    custom = custom_area_complex(dong, apt)
    if custom:
        rule = match_custom_area_rule(custom, area_m2)
        return rule[0] if rule else None
    return pyeong_string_to_group(display_pyeong)


def assign_pyeong_group_from_m2(
    area_m2: float,
    *,
    dong: str = "",
    apt: str = "",
) -> str | None:
    """
    전용면적(㎡)으로 24/34평형 반환. 삼부·잠실주공5·신반포2차는 전용 예외 규칙 적용.
    - 일반 24평형: 57.0 ≤ ㎡ < 63.0
    - 일반 34평형: 82.0 ≤ ㎡ < 87.0
    """
    if is_sambu_apartment(dong, apt):
        return assign_sambu_pyeong_group(area_m2)
    if is_jamsil_jugong5_apartment(dong, apt):
        return assign_jamsil_jugong5_pyeong_group(area_m2)
    if is_sinbanpo2_apartment(dong, apt):
        return assign_sinbanpo2_pyeong_group(area_m2)
    if is_dh_bangbae_apartment(dong, apt):
        return assign_dh_bangbae_pyeong_group(area_m2)
    if is_gaepo_woosung_apartment(dong, apt):
        return assign_gaepo_woosung_pyeong_group(area_m2)
    if is_sinhyundai_apartment(dong, apt):
        return assign_sinhyundai_pyeong_group(area_m2)
    if is_leadersone_apartment(dong, apt):
        return assign_leadersone_pyeong_group(area_m2)
    custom = custom_area_complex(dong, apt)
    if custom:
        rule = match_custom_area_rule(custom, area_m2)
        return rule[0] if rule else None
    m2 = _parse_area_m2(area_m2)
    if m2 is None:
        return None
    if 57.0 <= m2 < 63.0:
        return "24평형"
    if 82.0 <= m2 < 87.0:
        return "34평형"
    return None


def assign_pyeong_group_for_cache(
    area_m2: float,
    *,
    dong: str = "",
    apt: str = "",
    targets: list[TargetDict] | None = None,
) -> str | None:
    """캐시 저장용 평형그룹 — area_m2_to_pyeong_string() 기반."""
    try:
        m2 = _parse_area_m2(area_m2)
        if m2 is None:
            return None
        dong_s = _safe_str(dong)
        apt_s = _safe_str(apt)
        display = area_m2_to_pyeong_string(m2, dong=dong_s, apt=apt_s)
        if display is None:
            return None
        group = _group_for_display_pyeong(display, m2, dong=dong_s, apt=apt_s)
        if group is None:
            return None
        if is_allowed_area_m2(m2, group, dong=dong_s, apt=apt_s):
            return group
        return None
    except Exception as exc:
        _log_row_parse_error("pyeong_cache", exc)
        return None


def is_allowed_area_m2(
    area_m2: float,
    group: str,
    *,
    dong: str = "",
    apt: str = "",
) -> bool:
    """평형그룹과 전용면적(㎡)이 규칙에 일치하는지 검증."""
    if area_m2 is None or pd.isna(area_m2) or group not in ALLOWED_PYEONG_GROUPS:
        return False
    m2 = float(area_m2)
    if is_sambu_apartment(dong, apt):
        for label, lo, hi in get_sambu_area_rules():
            if label == group:
                return lo <= m2 < hi
        return False
    if is_jamsil_jugong5_apartment(dong, apt):
        for label, lo, hi in get_jamsil_jugong5_area_rules():
            if label == group:
                return lo <= m2 < hi
        return False
    if is_sinbanpo2_apartment(dong, apt):
        for label, lo, hi in get_sinbanpo2_area_rules():
            if label == group:
                return lo <= m2 < hi
        return False
    if is_dh_bangbae_apartment(dong, apt):
        for label, lo, hi in get_dh_bangbae_area_rules():
            if label == group:
                return lo <= m2 < hi
        return False
    if is_gaepo_woosung_apartment(dong, apt):
        for label, lo, hi in get_gaepo_woosung_area_rules():
            if label == group:
                return lo <= m2 <= hi
        return False
    if is_sinhyundai_apartment(dong, apt):
        for label, lo, hi in get_sinhyundai_area_rules():
            if label == group:
                return lo <= m2 <= hi
        return False
    if is_leadersone_apartment(dong, apt):
        return assign_leadersone_pyeong_group(m2) == group
    custom = custom_area_complex(dong, apt)
    if custom:
        rule = match_custom_area_rule(custom, m2)
        return rule is not None and rule[0] == group
    for label, lo, hi in AREA_M2_STRICT_RULES:
        if label == group:
            return lo <= m2 < hi
    return False


def get_data_start_ymd() -> str:
    return str(getattr(config, "DATA_START_YMD", "201401")).strip()


def generate_month_range(start_ymd: str, end: datetime | None = None) -> list[str]:
    """YYYYMM 목록 생성 (시작월 ~ 현재월)."""
    end = end or datetime.now()
    start_year = int(start_ymd[:4])
    start_month = int(start_ymd[4:6])
    months: list[str] = []
    year, month = start_year, start_month
    while (year, month) <= (end.year, end.month):
        months.append(f"{year}{month:02d}")
        month += 1
        if month > 12:
            month = 1
            year += 1
    return months


def validate_service_key() -> str:
    key = get_service_key()
    if not key or key == PLACEHOLDER_KEY:
        raise ValueError(
            "SERVICE_KEY가 비어 있습니다. Streamlit Cloud는 st.secrets['SERVICE_KEY'], "
            "로컬은 환경변수 SERVICE_KEY 또는 config.py의 SERVICE_KEY를 설정해 주세요."
        )
    return key


def get_service_key() -> str:
    """
    우선순위:
    1) Streamlit secrets
    2) 환경변수 SERVICE_KEY
    3) config.py SERVICE_KEY
    """
    try:
        import streamlit as st  # type: ignore

        if hasattr(st, "secrets"):
            secret = str(st.secrets.get("SERVICE_KEY", "")).strip()
            if secret:
                return secret
    except Exception:
        pass

    env_key = os.getenv("SERVICE_KEY", "").strip()
    if env_key:
        return env_key
    return str(getattr(config, "SERVICE_KEY", "")).strip()


def format_chart_label(apt_name: str, pyeong_group: str) -> str:
    """아실 스타일 표기: 잠실주공5 (34평형)"""
    return f"{apt_name} ({pyeong_group})"


def _safe_assign_pyeong_from_m2_row(row: pd.Series) -> str | None:
    try:
        apt = resolve_apt_for_pyeong_rules(row)
        dong = _safe_str(row.get("법정동", ""))
        m2 = _parse_area_m2(row.get("전용면적(㎡)"))
        display = area_m2_to_pyeong_string(m2, dong=dong, apt=apt)
        return _group_for_display_pyeong(display, m2, dong=dong, apt=apt) if display else None
    except Exception as exc:
        _log_row_parse_error("add_pyeong", exc)
        return None


def _safe_is_allowed_area_row(row: pd.Series) -> bool:
    try:
        return is_allowed_area_m2(
            _parse_area_m2(row.get("전용면적(㎡)")),
            _safe_str(row.get("평형그룹", "")),
            dong=_safe_str(row.get("법정동", "")),
            apt=resolve_apt_for_pyeong_rules(row),
        )
    except Exception as exc:
        _log_row_parse_error("area_allowed", exc)
        return False


def add_pyeong_columns(df: pd.DataFrame) -> pd.DataFrame:
    """초정밀 ㎡ 구간으로 24·34평형만 남기고 나머지는 전부 삭제합니다."""
    if df.empty:
        return df
    out = df.copy()
    if "전용면적(㎡)" not in out.columns:
        return out.iloc[0:0].copy()

    out["전용면적(㎡)"] = pd.to_numeric(out["전용면적(㎡)"], errors="coerce")
    out["평형그룹"] = out.apply(
        lambda r: _safe_assign_pyeong_from_m2_row(r),
        axis=1,
    )

    out["평형"] = out.apply(
        lambda r: area_m2_to_pyeong_string(
            r.get("전용면적(㎡)"),
            dong=_safe_str(r.get("법정동", "")),
            apt=resolve_apt_for_pyeong_rules(r),
        ),
        axis=1,
    )

    # 32평(70~74㎡)·90㎡+ 등 비허용 면적 즉시 삭제 — 44평·31평은 유지
    out = out[
        out["평형그룹"].isin(ALLOWED_PYEONG_GROUPS)
        & out["평형"].isin(ALLOWED_DISPLAY_PYEONG)
    ].copy()
    if out.empty:
        return out

    out["전용평수"] = (out["전용면적(㎡)"] * PYEONG_FROM_M2).round(2)
    out["전용면적(평)"] = out["전용평수"]

    return finalize_pyeong_dataframe(out)


def finalize_pyeong_dataframe(df: pd.DataFrame) -> pd.DataFrame:
    """
    평형그룹·차트라벨을 24/34평형만 남기도록 최종 정제.
    (32평형 등 잘못된 라벨 문자열 완전 제거)
    """
    if df.empty:
        return df

    out = df.copy()
    out["평형그룹"] = out["평형그룹"].where(
        out["평형그룹"].isin(ALLOWED_PYEONG_GROUPS), None
    )
    out = out.dropna(subset=["평형그룹", "평형"])

    if "전용면적(㎡)" in out.columns:
        out["전용면적(㎡)"] = pd.to_numeric(out["전용면적(㎡)"], errors="coerce")
        out = out[
            out.apply(_safe_is_allowed_area_row, axis=1)
        ].copy()

    display = out["타겟명"] if "타겟명" in out.columns else out["아파트"]
    # 면적 기반 평형 문자열 우선 (127㎡→44평, 107㎡→34평)
    out["평형"] = out.apply(
        lambda r: area_m2_to_pyeong_string(
            r.get("전용면적(㎡)"),
            dong=_safe_str(r.get("법정동", "")),
            apt=resolve_apt_for_pyeong_rules(r),
        ),
        axis=1,
    )
    out = out[out["평형"].isin(ALLOWED_DISPLAY_PYEONG)].copy()
    display = out["타겟명"] if "타겟명" in out.columns else out["아파트"]
    out["시리즈평형"] = [
        series_pyeong_for_row(str(n).strip(), str(g), str(p))
        for n, g, p in zip(display, out["평형그룹"], out["평형"])
    ]
    out["차트라벨"] = [
        format_chart_label(str(n).strip(), str(sp))
        for n, sp in zip(display, out["시리즈평형"])
    ]

    # 24평형·34평형 (+ SEPARATE_SERIES_PYEONG 분리 평형) 라벨만 허용
    allowed = "|".join(re.escape(p) for p in all_series_pyeong_labels())
    out = out[
        out["차트라벨"].str.fullmatch(rf".+ \(({allowed})\)", na=False)
    ].copy()
    return out


def separate_series_pyeong_map() -> dict[str, dict[str, str]]:
    """단지 표시명 → {분리 UI 평형: 일괄 선택용 내부 평형그룹}."""
    raw = getattr(config, "SEPARATE_SERIES_PYEONG", {}) or {}
    return {str(apt): {str(p): str(g) for p, g in m.items()} for apt, m in raw.items()}


def series_pyeong_for_row(apt_name: str, pyeong_group: str, display_pyeong: str) -> str:
    """차트 시리즈 평형 — 분리 대상(예: 리더스원 29평)이면 UI 평형, 아니면 평형그룹."""
    if display_pyeong in separate_series_pyeong_map().get(apt_name, {}):
        return display_pyeong
    return pyeong_group


def all_series_pyeong_labels() -> list[str]:
    extras = [p for m in separate_series_pyeong_map().values() for p in m]
    return ALLOWED_PYEONG_GROUPS + [p for p in dict.fromkeys(extras) if p not in ALLOWED_PYEONG_GROUPS]


def series_pyeong_rank(pyeong: str) -> float:
    """24평형(0) → 분리 평형(소속 그룹 + 0.5) → 34평형(1)."""
    base = {g: float(i) for i, g in enumerate(ALLOWED_PYEONG_GROUPS)}
    if pyeong in base:
        return base[pyeong]
    for m in separate_series_pyeong_map().values():
        if pyeong in m:
            return base.get(m[pyeong], 998.0) + 0.5
    return 999.0


def enrich_chart_columns(df: pd.DataFrame) -> pd.DataFrame:
    """차트 렌더링용 컬럼을 미리 계산해 선택 변경 시 즉시 반응하도록 합니다."""
    if df.empty:
        return df
    out = df.copy()
    if "계약일자_표시" not in out.columns:
        out["계약일자_표시"] = pd.to_datetime(
            out["계약일자"], format="%Y%m%d", errors="coerce"
        )
    if "층표시" not in out.columns:
        floors = out.get("층", pd.Series("-", index=out.index)).fillna("-").astype(str)
        out["층표시"] = floors.where(floors.str.endswith("층"), floors + "층")
    if "면적표시" not in out.columns:
        out["면적표시"] = out.apply(
            lambda r: (
                f"{r['전용면적(㎡)']:.2f}㎡ · {r['전용평수']:.1f}평"
                if pd.notna(r.get("전용면적(㎡)"))
                else "-"
            ),
            axis=1,
        )
    return out


def _text(elem: ET.Element | None) -> str:
    if elem is None or elem.text is None:
        return ""
    return elem.text.strip()


def _parse_amount(value: str) -> float | None:
    cleaned = re.sub(r"[^\d.]", "", value or "")
    return float(cleaned) if cleaned else None


def _parse_area_m2(value: object) -> float | None:
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    cleaned = re.sub(r"[^\d.]", "", str(value).strip())
    if not cleaned:
        return None
    try:
        result = float(cleaned)
        if pd.isna(result):
            return None
        return result
    except (TypeError, ValueError):
        return None


def row_matches_crawl_target(row: dict[str, str] | pd.Series) -> bool:
    """국토부 API aptNm이 수집 대상(CRAWL_APARTMENT_API_NAMES·TARGET)인지."""
    try:
        dong = _safe_str(row.get("법정동", ""))  # type: ignore[union-attr]
        apt = _safe_str(row.get("아파트", ""))  # type: ignore[union-attr]
        if not apt:
            return False
        if (
            is_gaepo_woosung_apartment(dong, apt)
            or is_sinhyundai_apartment(dong, apt)
            or is_sambu_apartment(dong, apt)
            or is_jamsil_jugong5_apartment(dong, apt)
            or is_sinbanpo2_apartment(dong, apt)
            or is_dh_bangbae_apartment(dong, apt)
        ):
            return True
        apt_norm = re.sub(r"\s+", "", apt)
        for name in getattr(config, "CRAWL_APARTMENT_API_NAMES", []):
            n = re.sub(r"\s+", "", _safe_str(name))
            if not n:
                continue
            if apt_norm == n or n in apt_norm or apt == _safe_str(name):
                return True
        targets = parse_targets(getattr(config, "TARGET_APARTMENTS", []))
        if not targets:
            return False
        mini = pd.DataFrame(
            [{"법정동": dong, "아파트": apt, "전용면적(㎡)": row.get("전용면적(㎡)", "")}]  # type: ignore[union-attr]
        )
        return not filter_by_targets(mini, targets).empty
    except Exception as exc:
        _log_row_parse_error("crawl_target_match", exc)
        return False


def get_data_cache_fingerprint(*, app_cache_version: str = "") -> str:
    """Supabase 테이블 행 수·최신 계약일자 해시 — Streamlit st.cache_data 무효화용."""
    import hashlib

    from database import RENTS_TABLE, SALES_TABLE, get_table_fingerprint

    parts: list[str] = [
        str(getattr(config, "CRAWL_DATA_VERSION", "")),
        str(app_cache_version),
        get_table_fingerprint(SALES_TABLE),
        get_table_fingerprint(RENTS_TABLE),
    ]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]


def _read_crawl_version_stamp() -> str:
    if not CRAWL_VERSION_FILE.exists():
        return ""
    return CRAWL_VERSION_FILE.read_text(encoding="utf-8").strip()


def _write_crawl_version_stamp() -> None:
    version = str(getattr(config, "CRAWL_DATA_VERSION", ""))
    CRAWL_VERSION_FILE.write_text(version, encoding="utf-8")


def crawl_version_changed() -> bool:
    expected = str(getattr(config, "CRAWL_DATA_VERSION", ""))
    return _read_crawl_version_stamp() != expected


def _slot_pair_key(lawd_cd: str, deal_ymd: str) -> str:
    return f"{lawd_cd}|{deal_ymd}"


def _parse_slot_pair_key(key: str) -> tuple[str, str]:
    lawd, ym = str(key).split("|", 1)
    return lawd, ym


def _load_slot_manifest() -> dict[str, list[str]]:
    if not SLOT_MANIFEST_FILE.exists():
        return {"sale": [], "rent": []}
    try:
        data = json.loads(SLOT_MANIFEST_FILE.read_text(encoding="utf-8"))
        return {
            "sale": [str(x) for x in data.get("sale", [])],
            "rent": [str(x) for x in data.get("rent", [])],
        }
    except Exception:
        return {"sale": [], "rent": []}


def _save_slot_manifest(data: dict[str, list[str]]) -> None:
    SLOT_MANIFEST_FILE.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _manifest_slots_as_pairs(kind: CacheKind) -> set[tuple[str, str]]:
    keys = _load_slot_manifest().get(kind, [])
    out: set[tuple[str, str]] = set()
    for k in keys:
        try:
            out.add(_parse_slot_pair_key(k))
        except ValueError:
            continue
    return out


def mark_slots_fetched(kind: CacheKind, slots: Iterable[tuple[str, str]]) -> None:
    """API 조회 완료 슬롯 기록 — 빈 응답 월도 600/600 추적에 포함."""
    data = _load_slot_manifest()
    current = set(data.get(kind, []))
    for lawd, ym in slots:
        current.add(_slot_pair_key(lawd, ym))
    data[kind] = sorted(current)
    _save_slot_manifest(data)


def clear_slot_manifest(kind: CacheKind | None = None) -> None:
    if kind is None:
        _save_slot_manifest({"sale": [], "rent": []})
        return
    data = _load_slot_manifest()
    data[kind] = []
    _save_slot_manifest(data)


def get_filled_slots(cached: pd.DataFrame, kind: CacheKind) -> set[tuple[str, str]]:
    """CSV 행 + 수집 완료 매니페스트 기준 채워진 (지역×월) 슬롯."""
    from_csv = _cached_keys(cached) if not cached.empty else set()
    return from_csv | _manifest_slots_as_pairs(kind)


def get_filled_slot_count(kind: CacheKind) -> int:
    """전체 테이블 로드 없이 manifest + DB DISTINCT 슬롯 수."""
    from database import RENTS_TABLE, SALES_TABLE, get_distinct_slot_pairs

    table = SALES_TABLE if kind == "sale" else RENTS_TABLE
    return len(_manifest_slots_as_pairs(kind) | get_distinct_slot_pairs(table))


def get_recent_refresh_months(
    n: int = 2,
    *,
    as_of: datetime | None = None,
) -> list[str]:
    """현재월·직전월 등 최근 N개월 YYYYMM (호출 시점 기준, 30일 신고 지연 반영용 재수집)."""
    ref = as_of or datetime.now()
    months = generate_month_range(get_data_start_ymd(), end=ref)
    if not months:
        return []
    return months[-n:] if len(months) >= n else list(months)


def plan_incremental_update_tasks(
    *,
    cached: pd.DataFrame,
    kind: CacheKind,
    lawd_codes: list[str],
    all_months: list[str],
    recent_n: int = 2,
    as_of: datetime | None = None,
) -> tuple[list[tuple[str, str]], set[tuple[str, str]]]:
    """
    차분 수집 작업 목록.
    - 최근 recent_n개월(기본 2=현재월+직전월): 항상 재수집(덮어쓰기)
    - 그 외: filled에 없는 누락 슬롯만
    """
    filled = get_filled_slots(cached, kind)
    recent_months = get_recent_refresh_months(recent_n, as_of=as_of)
    refresh_slots = {(lawd, ym) for lawd in lawd_codes for ym in recent_months}

    tasks: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    for lawd in lawd_codes:
        for ym in recent_months:
            slot = (lawd, ym)
            if slot not in seen:
                tasks.append(slot)
                seen.add(slot)

    for lawd in lawd_codes:
        for ym in all_months:
            slot = (lawd, ym)
            if slot not in filled and slot not in seen:
                tasks.append(slot)
                seen.add(slot)

    return tasks, refresh_slots


def _recent_refresh_month_count() -> int:
    return int(getattr(config, "RECENT_REFRESH_MONTHS", 2))


def prepare_incremental_cache_update(
    cached: pd.DataFrame,
    *,
    kind: CacheKind,
    lawd_codes: list[str],
    as_of: datetime | None = None,
    recent_n: int | None = None,
) -> tuple[
    pd.DataFrame,
    list[tuple[str, str]],
    set[tuple[str, str]],
    datetime,
    list[str],
    list[str],
]:
    """
    차분 수집 공통 준비 — 호출 시점 기준 최근 N개월 슬롯 삭제 후 재수집 작업 목록 반환.
    매매·전월세 update_cache / update_rent_cache 에서 동일하게 사용.
    """
    ref = as_of or datetime.now()
    n = recent_n if recent_n is not None else _recent_refresh_month_count()
    all_months = generate_month_range(get_data_start_ymd(), end=ref)
    recent_months = get_recent_refresh_months(n, as_of=ref)
    tasks, refresh_slots = plan_incremental_update_tasks(
        cached=cached,
        kind=kind,
        lawd_codes=lawd_codes,
        all_months=all_months,
        recent_n=n,
        as_of=ref,
    )
    return cached, tasks, refresh_slots, ref, recent_months, all_months


def log_incremental_refresh_plan(
    kind_label: str,
    *,
    as_of: datetime,
    recent_months: list[str],
    refresh_slots: set[tuple[str, str]],
    lawd_count: int,
) -> None:
    ym_labels = ", ".join(f"{m[:4]}.{m[4:]}" for m in recent_months)
    print(
        f"[REFRESH] [{kind_label}] 동적 2개월 강제 재수집 "
        f"({ym_labels}) · {lawd_count}개 구 · {len(refresh_slots)}슬롯 · "
        f"기준 {as_of:%Y-%m-%d %H:%M} (슬롯별 API 성공 후 덮어쓰기)",
        flush=True,
    )


def build_backfill_slots(
    lawd_codes: list[str],
    start_ymd: str,
    *,
    as_of: datetime | None = None,
) -> list[tuple[str, str]]:
    """부분 재수집 슬롯 — 선택한 구 × start_ymd~현재월."""
    allowed = _as_list(config.LAWD_CD)
    unknown = [cd for cd in lawd_codes if cd not in allowed]
    if unknown:
        raise ValueError(f"config.LAWD_CD에 없는 지역코드: {', '.join(unknown)}")
    start = max(str(start_ymd), get_data_start_ymd())
    months = generate_month_range(start, end=as_of or datetime.now())
    return [(lawd, ym) for lawd in lawd_codes for ym in months]


def log_backfill_plan(kind_label: str, tasks: list[tuple[str, str]]) -> None:
    if not tasks:
        return
    lawds = sorted({lawd for lawd, _ in tasks})
    months = sorted({ym for _, ym in tasks})
    print(
        f"[BACKFILL] [{kind_label}] 부분 재수집 {', '.join(lawds)} · "
        f"{months[0][:4]}.{months[0][4:]}~{months[-1][:4]}.{months[-1][4:]} · "
        f"{len(tasks)}슬롯 (기존 행 덮어쓰기, 나머지 캐시 유지)",
        flush=True,
    )


def _update_mode_label(
    force_rebuild: bool,
    backfill_slots: list[tuple[str, str]] | None,
) -> str:
    if force_rebuild:
        return "전체 재수집"
    if backfill_slots is not None:
        return "부분 재수집"
    return "차분(누락+최근2개월)"


def drop_cache_slots(
    df: pd.DataFrame,
    slots: set[tuple[str, str]],
) -> pd.DataFrame:
    """재수집할 (지역×월) 기존 행 제거 — API 결과로 덮어쓰기."""
    if df.empty or not slots:
        return df
    if "조회지역코드" not in df.columns or "조회계약년월" not in df.columns:
        return df
    lawd_s = df["조회지역코드"].astype(str)
    ym_s = df["조회계약년월"].astype(str)
    drop_mask = pd.Series(False, index=df.index)
    for lawd, ym in slots:
        drop_mask |= (lawd_s == lawd) & (ym_s == ym)
    return df.loc[~drop_mask].copy()


def reprocess_sale_cache() -> pd.DataFrame:
    """기존 매매 캐시 CSV — 평형·타겟 규칙 재적용 후 저장."""
    cached = load_cached_data()
    if cached.empty:
        return cached
    out = enforce_strict_pyeong_on_dataframe(cached)
    if not out.empty:
        out = out.drop_duplicates(
            subset=[
                "조회지역코드",
                "조회계약년월",
                "아파트",
                "계약일자",
                "거래금액(만원)",
                "전용면적(㎡)",
                "층",
            ],
            keep="last",
        )
        if not frame_rows_unchanged(cached, out):
            save_cached_data(out)
    return out


def frame_rows_unchanged(before: pd.DataFrame, after: pd.DataFrame) -> bool:
    """재처리 결과가 기존과 같으면(행 수·평형그룹 분포 동일) 전체 저장 생략 — 불필요한 테이블 잠금 방지."""
    if len(before) != len(after):
        return False
    if "평형그룹" not in before.columns or "평형그룹" not in after.columns:
        return False
    counts_before = before["평형그룹"].astype(str).value_counts().sort_index()
    counts_after = after["평형그룹"].astype(str).value_counts().sort_index()
    return counts_before.equals(counts_after)


def import_supplemental_rent_csv(csv_path: Path | None = None) -> int:
    """
    전월세 전용 보충 CSV → rent_data.csv 병합.
    data.csv(매매 거래금액만 있는 파일) 등은 절대 병합하지 않음.
    """
    from rent_service import (
        compute_converted_jeonse_deposit,
        enforce_strict_pyeong_on_rent_dataframe,
        load_cached_rent_data,
        save_cached_rent_data,
    )

    rel = str(getattr(config, "SUPPLEMENTAL_RENT_CSV", "") or "").strip()
    if not rel:
        return 0
    path = csv_path or (BASE_DIR / rel)
    if not path.exists():
        return 0

    raw = pd.read_csv(path, encoding="utf-8-sig", low_memory=False)
    if raw.empty or "아파트" not in raw.columns:
        return 0

    area_col = "전용면적(㎡)" if "전용면적(㎡)" in raw.columns else "전용면적"
    rows: list[dict[str, object]] = []
    for _, r in raw.iterrows():
        try:
            tx_type = _safe_str(r.get("거래유형", ""))
            if tx_type == TRANSACTION_TYPE_SALE:
                continue

            deposit = _parse_amount(str(r.get("보증금(만원)", "")))
            monthly = _parse_amount(str(r.get("월세(만원)", "")))
            if deposit is None and monthly is None:
                # 거래금액(만원)만 있는 행 = 매매 보충 데이터 → 전월세 캐시 병합 금지
                continue
            if tx_type and tx_type != TRANSACTION_TYPE_RENT:
                continue

            row_dict = {
                "법정동": _safe_str(r.get("법정동", "")),
                "아파트": _safe_str(r.get("아파트", "")),
                "전용면적(㎡)": r.get(area_col, r.get("전용면적(㎡)")),
            }
            if not row_matches_crawl_target(row_dict):
                continue
            m2 = _parse_area_m2(row_dict.get("전용면적(㎡)"))
            if m2 is None:
                continue
            if not is_area_in_collection_whitelist(
                m2,
                dong=row_dict["법정동"],
                apt=row_dict["아파트"],
            ):
                continue
            group = assign_pyeong_group_for_cache(
                m2,
                dong=row_dict["법정동"],
                apt=row_dict["아파트"],
            )
            if group is None:
                continue

            converted = compute_converted_jeonse_deposit(deposit, monthly)
            if converted is None:
                continue
            contract_date = _safe_str(r.get("계약일자", ""))
            deal_ym = _safe_str(
                r.get("조회계약년월", contract_date[:6] if len(contract_date) >= 6 else "")
            )
            rows.append(
                {
                    "아파트": row_dict["아파트"],
                    "건축년도": r.get("건축년도", ""),
                    "계약기간": r.get("계약기간", ""),
                    "계약구분": r.get("계약구분", ""),
                    "계약일": _safe_str(r.get("계약일", "")),
                    "계약월": _safe_str(r.get("계약월", "")),
                    "계약년": _safe_str(r.get("계약년", "")),
                    "보증금(만원)": deposit or 0.0,
                    "전용면적(㎡)": m2,
                    "층": r.get("층", ""),
                    "지번": r.get("지번", ""),
                    "월세(만원)": monthly or 0.0,
                    "종전계약보증금": r.get("종전계약보증금", ""),
                    "종전계약월세": r.get("종전계약월세", ""),
                    "지역코드": r.get("지역코드", r.get("조회지역코드", "11680")),
                    "법정동": row_dict["법정동"],
                    "갱신요구권사용": r.get("갱신요구권사용", ""),
                    "평형그룹": group,
                    "환산보증금(만원)": converted,
                    "거래금액(만원)": converted,
                    "거래유형": TRANSACTION_TYPE_RENT,
                    "조회지역코드": _safe_str(r.get("조회지역코드", "11680")),
                    "조회계약년월": deal_ym,
                    "계약일자": contract_date,
                }
            )
        except Exception as exc:
            _log_row_parse_error("supplemental_csv", exc)
            continue

    if not rows:
        return 0

    supplement = enforce_strict_pyeong_on_rent_dataframe(pd.DataFrame(rows))
    if supplement.empty:
        return 0

    cached = load_cached_rent_data()
    combined = (
        pd.concat([cached, supplement], ignore_index=True)
        if not cached.empty
        else supplement
    )
    combined = combined.drop_duplicates(
        subset=[
            "조회지역코드",
            "조회계약년월",
            "아파트",
            "계약일자",
            "거래금액(만원)",
            "전용면적(㎡)",
            "층",
        ],
        keep="last",
    )
    save_cached_rent_data(combined)
    return len(supplement)


def reprocess_rent_cache(*, import_supplemental: bool = False) -> pd.DataFrame:
    """기존 전월세 캐시 — 전월세 전용 평형 재적용 후 저장 (매매 파이프라인과 분리)."""
    from rent_service import (
        dedupe_rent_cache_rows,
        enforce_strict_pyeong_on_rent_dataframe,
        load_cached_rent_data,
        purge_rent_sale_cross_contamination,
        save_cached_rent_data,
    )

    loaded = load_cached_rent_data()
    if not loaded.empty:
        cached = enforce_strict_pyeong_on_rent_dataframe(loaded)
        cached = purge_rent_sale_cross_contamination(cached)
        cached = dedupe_rent_cache_rows(cached)
        if not frame_rows_unchanged(loaded, cached):
            save_cached_rent_data(cached)
    if import_supplemental:
        import_supplemental_rent_csv()
    return load_cached_rent_data()


def refresh_local_cache_files(*, import_supplemental: bool = False) -> dict[str, int]:
    """API 없이 로컬 CSV 재처리 (매매·전월세 각각 독립)."""
    sale = reprocess_sale_cache()
    rent = reprocess_rent_cache(import_supplemental=import_supplemental)
    _write_crawl_version_stamp()
    return {"sale_rows": len(sale), "rent_rows": len(rent)}


def classify_row_at_ingest(row: dict[str, str]) -> dict[str, str] | None:
    """
    API 행 1건 — CRAWL_APARTMENT_API_NAMES·TARGET_APARTMENTS 매칭 후 평형 부여.
    비허용 면적·비타겟 단지는 None(폐기).
    """
    try:
        if not row_matches_crawl_target(row):
            return None
        m2 = _parse_area_m2(row.get("전용면적(㎡)"))
        if m2 is None:
            return None
        dong = _safe_str(row.get("법정동", ""))
        apt = _safe_str(row.get("아파트", ""))
        if not is_area_in_collection_whitelist(m2, dong=dong, apt=apt):
            return None
        targets = parse_targets(getattr(config, "TARGET_APARTMENTS", []))
        group = assign_pyeong_group_for_cache(
            m2,
            dong=dong,
            apt=apt,
            targets=targets,
        )
        if group is None:
            return None
        row = dict(row)
        row["전용면적(㎡)"] = str(m2)
        row["평형그룹"] = group
        row["거래유형"] = TRANSACTION_TYPE_SALE
        return row
    except Exception as exc:
        _log_row_parse_error("classify_ingest", exc)
        return None


# 캐시에 남아 있을 수 있는 파생 컬럼 — 항상 전용면적(㎡)에서 재계산
_DERIVED_DASHBOARD_COLUMNS = (
    "평형그룹",
    "평형",
    "시리즈평형",
    "차트라벨",
    "전용평수",
    "전용면적(평)",
    "면적표시",
    "계약일자_표시",
    "층표시",
)


def _item_to_row(item: ET.Element) -> dict[str, str]:
    row: dict[str, str] = {}
    for child in item:
        tag = child.tag.split("}")[-1] if "}" in child.tag else child.tag
        col = FIELD_MAP.get(tag)
        if col:
            row[col] = _text(child)
    return row


def fetch_apt_trade_data(
    service_key: str,
    lawd_cd: str,
    deal_ymd: str,
    page_size: int = 1000,
) -> pd.DataFrame:
    all_rows: list[dict[str, str]] = []
    page_no = 1
    ctx = f"trade {lawd_cd}/{deal_ymd}"

    while page_no <= API_MAX_PAGES:
        page_ctx = f"{ctx} page={page_no}"
        try:
            params = {
                "serviceKey": service_key,
                "LAWD_CD": lawd_cd,
                "DEAL_YMD": deal_ymd,
                "pageNo": page_no,
                "numOfRows": page_size,
            }
            response = _requests_get_with_retries(API_URL, params, context=page_ctx)
            if response is None:
                raise ApiFetchError(f"응답 없음(시간 초과·연결 실패) page={page_no}")

            root = _parse_api_xml_root(response.content, context=page_ctx)
            if root is None:
                raise ApiFetchError(f"응답 해석 실패 page={page_no}")

            auth_error = _text(root.find(".//returnAuthMsg"))
            if auth_error:
                raise ApiFetchError(f"인증키 오류: {auth_error}")

            result_code = _text(root.find(".//resultCode"))
            result_msg = _text(root.find(".//resultMsg"))
            if result_code and result_code not in API_OK_RESULT_CODES:
                raise ApiFetchError(f"API 오류 ({result_code}): {result_msg}")

            items = root.findall(".//item") or []
            if not items:
                break

            for item in items:
                try:
                    row = _item_to_row(item)
                    if not row:
                        continue
                    classified = classify_row_at_ingest(row)
                    if classified:
                        all_rows.append(classified)
                except Exception as exc:
                    _log_row_parse_error("fetch_trade", exc)
                    continue

            total_count = _safe_parse_int(_text(root.find(".//totalCount")))
            if total_count is not None and page_no * page_size >= total_count:
                break
            if len(items) < page_size:
                break
            page_no += 1
        except ApiFetchError:
            raise
        except Exception as exc:
            raise ApiFetchError(f"{type(exc).__name__}: {exc}") from exc

    return pd.DataFrame(all_rows)


def normalize_raw_dataframe(df: pd.DataFrame) -> pd.DataFrame:
    """캐시용 기본 정제 (타겟 필터 전)."""
    if df.empty:
        return df
    out = df.copy()
    for col in ("계약년", "계약월", "계약일"):
        if col not in out.columns:
            out[col] = ""
    out["계약년"] = out["계약년"].astype(str).str.replace(r"\D", "", regex=True)
    out["계약월"] = out["계약월"].astype(str).str.replace(r"\D", "", regex=True)
    out["계약일"] = out["계약일"].astype(str).str.replace(r"\D", "", regex=True)
    out["계약월"] = out["계약월"].str.zfill(2).str[-2:]
    day = out["계약일"].str.replace(r"\D", "", regex=True)
    day = day.where(day.str.len() > 0, "01").str.zfill(2).str[-2:]
    out["계약일"] = day
    out["계약일자"] = out["계약년"] + out["계약월"] + out["계약일"]
    out["거래금액(만원)"] = out.get("거래금액(만원)", pd.Series(dtype=object)).apply(
        lambda x: _parse_amount(str(x))
    )
    if "전용면적(㎡)" in out.columns:
        out["전용면적(㎡)"] = pd.to_numeric(
            out["전용면적(㎡)"].astype(str).str.replace(",", "", regex=False),
            errors="coerce",
        )
    if "법정동" in out.columns:
        out["법정동"] = out["법정동"].fillna("").astype(str)
    if "아파트" in out.columns:
        out["아파트"] = out["아파트"].fillna("").astype(str)
    return out


def enforce_strict_pyeong_on_dataframe(df: pd.DataFrame) -> pd.DataFrame:
    """전용면적(㎡) 기준으로 평형그룹을 재부여·검증하고 비허용 행을 삭제합니다."""
    if df.empty:
        return df
    try:
        out = normalize_raw_dataframe(df)
    except Exception as exc:
        _log_row_parse_error("normalize_raw", exc)
        return df.iloc[0:0].copy()
    targets = parse_targets(getattr(config, "TARGET_APARTMENTS", []))
    out["평형그룹"] = out.apply(
        lambda r: _safe_assign_pyeong_group_for_row(r, targets=targets),
        axis=1,
    )
    return out[out["평형그룹"].notna()].copy()


def _target_row_mask(df: pd.DataFrame, target: TargetDict) -> pd.Series:
    """타겟 단지 행 매칭 (exact_name·번들 매칭·regex 유연화)."""
    if not {"법정동", "아파트"}.issubset(df.columns):
        return pd.Series(False, index=df.index)
    dong_col = df["법정동"].fillna("").astype(str)
    apt_series = df["아파트"].fillna("").astype(str).str.strip()
    if target.get("match_all_gaepo_woosung"):
        return pd.Series(
            [
                is_gaepo_woosung_apartment(d, a)
                for d, a in zip(dong_col, apt_series, strict=False)
            ],
            index=df.index,
        )
    if target.get("match_all_sinhyundai"):
        return pd.Series(
            [
                is_sinhyundai_apartment(d, a)
                for d, a in zip(dong_col, apt_series, strict=False)
            ],
            index=df.index,
        )
    if target.get("match_dh_bangbae"):
        return pd.Series(
            [
                is_dh_bangbae_apartment(d, a)
                for d, a in zip(dong_col, apt_series, strict=False)
            ],
            index=df.index,
        )
    dong = target["dong"]
    name = target["name"]
    dong_mask = dong_col.str.contains(dong, case=False, na=False)
    label = str(target.get("label") or "").strip()
    j5_label = str(getattr(config, "JAMSIL_JUGONG5_LABEL", "잠실주공5단지"))
    if label == j5_label or name == str(
        getattr(config, "JAMSIL_JUGONG5_APT_NAME", "주공아파트 5단지")
    ):
        apt_mask = pd.Series(
            [
                is_jamsil_jugong5_apartment(d, a)
                for d, a in zip(dong_col, apt_series, strict=False)
            ],
            index=df.index,
        )
        return dong_mask & apt_mask
    if target.get("exact_name") is True:
        apt_mask = apt_series == name
        if label and label != name:
            apt_mask = apt_mask | (apt_series == label)
        apt_mask = apt_mask | apt_series.map(
            lambda a: normalize_apartment_name_key(a)
            == normalize_apartment_name_key(name)
        )
    else:
        apt_mask = apt_series.str.contains(name, case=False, na=False)
        if label and label != name:
            apt_mask = apt_mask | apt_series.str.contains(label, case=False, na=False)
    return dong_mask & apt_mask


def filter_by_targets(df: pd.DataFrame, targets: list[TargetDict]) -> pd.DataFrame:
    if df.empty or not {"법정동", "아파트"}.issubset(df.columns):
        return df.iloc[0:0].copy()

    pieces: list[pd.DataFrame] = []
    for target in targets:
        dong, name = target["dong"], target["name"]
        display_name = target.get("label") or name
        label = target_label(target)
        mask = _target_row_mask(df, target)
        chunk = df.loc[mask].copy()
        if chunk.empty:
            continue
        chunk["타겟라벨"] = label
        chunk["타겟동"] = dong
        chunk["타겟명"] = display_name
        if display_name == str(getattr(config, "GAEPO_WOOSUNG_LABEL", "개포우성 1,2차")):
            chunk["아파트"] = display_name
        if display_name == str(getattr(config, "SINHYUNDAI_LABEL", "신현대")):
            chunk["아파트"] = display_name
        if display_name == str(getattr(config, "JAMSIL_JUGONG5_LABEL", "잠실주공5단지")):
            chunk["아파트"] = display_name
        if display_name == str(getattr(config, "SINBANPO2_LABEL", "신반포2차")):
            chunk["아파트"] = display_name
        if display_name == str(getattr(config, "DH_BANGBAE_LABEL", "디에이치 방배")):
            chunk["아파트"] = display_name
        if display_name in {
            str(c.get("label", "")) for c in getattr(config, "CUSTOM_AREA_COMPLEXES", []) or []
        }:
            chunk["아파트"] = display_name
        pieces.append(chunk)
    return pd.concat(pieces, ignore_index=True) if pieces else df.iloc[0:0].copy()


def _cached_keys(df: pd.DataFrame) -> set[tuple[str, str]]:
    if df.empty or "조회지역코드" not in df.columns or "조회계약년월" not in df.columns:
        return set()
    return set(
        zip(
            df["조회지역코드"].astype(str),
            df["조회계약년월"].astype(str),
        )
    )


def filter_sale_transactions(df: pd.DataFrame) -> pd.DataFrame:
    """매매 캐시 — 전월세 행 제거 + 거래유형 고정."""
    if df.empty:
        return df
    out = df.copy()
    if "거래유형" in out.columns:
        mask = out["거래유형"].astype(str).str.strip().isin(("", TRANSACTION_TYPE_SALE, "nan"))
        out = out[mask | out["거래유형"].isna()].copy()
    out["거래유형"] = TRANSACTION_TYPE_SALE
    return out


def _resolve_sale_cache_path() -> Path:
    if SALE_CACHE_CSV.exists():
        return SALE_CACHE_CSV
    if LEGACY_SALE_CACHE_CSV.exists():
        return LEGACY_SALE_CACHE_CSV
    return SALE_CACHE_CSV


def load_cached_data() -> pd.DataFrame:
    from database import SALES_TABLE, read_table

    raw = read_table(SALES_TABLE)
    if raw.empty:
        return raw
    return filter_sale_transactions(raw)


def save_cached_data(
    df: pd.DataFrame,
    *,
    slots: set[tuple[str, str]] | None = None,
) -> None:
    """매매 캐시 저장. slots 지정 시 해당 (지역×월) 행만 교체 — 테이블 잠금 없이 중간 저장."""
    from database import SALE_DEDUP_COLUMNS, SALES_TABLE, write_table

    out = filter_sale_transactions(df)
    save_slot_rows_or_full(out, SALES_TABLE, SALE_DEDUP_COLUMNS, slots)


def save_slot_rows_or_full(
    df: pd.DataFrame,
    table_name: str,
    dedup_columns: list[str],
    slots: set[tuple[str, str]] | None,
) -> None:
    """슬롯 단위 교체 시도 → 실패(컬럼·타입 불일치 등) 시 전체 테이블 저장으로 대체."""
    from database import replace_slot_rows, write_table

    if slots is None:
        write_table(df, table_name, dedup_columns=dedup_columns)
        return
    if not slots:
        return
    try:
        replace_slot_rows(df, table_name, slots, dedup_columns=dedup_columns)
    except Exception as exc:
        _log_row_parse_error(f"replace_slot_rows:{table_name}", exc)
        write_table(df, table_name, dedup_columns=dedup_columns)


def clear_cache_file() -> None:
    from database import SALES_TABLE, clear_table

    clear_table(SALES_TABLE)


def _region_label(lawd_cd: str, index: int) -> str:
    regions = _as_list(getattr(config, "REGION_NAME", []))
    return regions[index] if index < len(regions) else lawd_cd


def rebuild_cache_from_scratch(progress: ProgressCallback = None) -> pd.DataFrame:
    """기존 캐시를 삭제하고 API에서 전 구간을 새로 수집합니다."""
    clear_cache_file()
    clear_slot_manifest("sale")
    return update_cache(progress=progress, force_rebuild=True)


def update_cache(
    progress: ProgressCallback = None,
    force_rebuild: bool = False,
    backfill_slots: list[tuple[str, str]] | None = None,
) -> pd.DataFrame:
    """
    캐시 CSV를 읽고, 누락된 (지역×월)만 API로 추가 수집합니다.
    force_rebuild=True 이면 캐시를 비우고 2014-01~현재월 전체를 재수집합니다.
    backfill_slots 지정 시 해당 (지역×월)만 재수집·덮어쓰기합니다 (나머지 캐시 유지).
    수집 시점마다 전용면적(㎡)으로 24/34평형만 분류·저장합니다.
    """
    service_key = validate_service_key()
    lawd_codes = _as_list(config.LAWD_CD)
    as_of = datetime.now()

    if crawl_version_changed() and not force_rebuild:
        if progress:
            progress(0.0, "수집 규칙 변경 반영 — 기존 매매 데이터 재처리 중... (수 분 걸릴 수 있음)")
        try:
            reprocess_sale_cache()
            _write_crawl_version_stamp()
        except Exception as exc:
            _log_row_parse_error("version_reprocess_sale", exc)

    refresh_slots: set[tuple[str, str]] = set()
    recent_months: list[str] = []

    if force_rebuild:
        all_months = generate_month_range(get_data_start_ymd(), end=as_of)
        clear_cache_file()
        clear_slot_manifest("sale")
        cached = pd.DataFrame()
        tasks = [(lawd, ym) for lawd in lawd_codes for ym in all_months]
        refresh_slots = set()
    elif backfill_slots is not None:
        cached = load_cached_data()
        tasks = list(backfill_slots)
        refresh_slots = set(tasks)
        all_months = sorted({ym for _, ym in tasks})
        log_backfill_plan("매매", tasks)
    else:
        cached = load_cached_data()
        (
            cached,
            tasks,
            refresh_slots,
            as_of,
            recent_months,
            all_months,
        ) = prepare_incremental_cache_update(
            cached,
            kind="sale",
            lawd_codes=lawd_codes,
            as_of=as_of,
        )
        log_incremental_refresh_plan(
            "매매",
            as_of=as_of,
            recent_months=recent_months,
            refresh_slots=refresh_slots,
            lawd_count=len(lawd_codes),
        )

    total_tasks = len(tasks)
    new_frames: list[pd.DataFrame] = []
    # 마지막 중간 저장 이후 API 조회에 성공한 슬롯 — DB에는 이 슬롯 행만 교체 저장
    pending_slots: set[tuple[str, str]] = set()

    try:
        print(
            f"[START] [매매] {len(lawd_codes)}개 구 x {len(all_months)}개월 = "
            f"{total_tasks} 슬롯 ({_update_mode_label(force_rebuild, backfill_slots)})",
            flush=True,
        )
        for i, cd in enumerate(lawd_codes):
            print(f"  - {_region_label(cd, i)} ({cd})", flush=True)
    except Exception:
        pass

    def _flush_sale_frames(*, final: bool = False, reason: str = "") -> None:
        """force_rebuild 중에도 월별 수집분을 디스크에 누적 저장."""
        nonlocal cached, new_frames, pending_slots
        if not new_frames and not pending_slots:
            return
        try:
            new_df = (
                enforce_strict_pyeong_on_dataframe(pd.concat(new_frames, ignore_index=True))
                if new_frames
                else pd.DataFrame()
            )
            if not new_df.empty:
                cached = (
                    pd.concat([cached, new_df], ignore_index=True)
                    if not cached.empty
                    else new_df
                )
                cached = cached.drop_duplicates(
                    subset=[
                        "조회지역코드",
                        "조회계약년월",
                        "아파트",
                        "계약일자",
                        "거래금액(만원)",
                        "전용면적(㎡)",
                        "층",
                    ],
                    keep="last",
                )
            if not cached.empty:
                save_cached_data(cached, slots=pending_slots)
            new_frames = []
            pending_slots = set()
            if reason:
                try:
                    print(
                        f"[SAVE] [매매] 중간 저장 ({reason}) - 누적 {len(cached):,}건 -> apt_sales",
                        flush=True,
                    )
                except Exception:
                    pass
        except Exception as exc:
            _log_row_parse_error("flush_sale_frames" if not final else "merge_all_frames", exc)

    for idx, (lawd_cd, deal_ymd) in enumerate(tasks, start=1):
        region = _region_label(lawd_cd, lawd_codes.index(lawd_cd))
        year, month = deal_ymd[:4], deal_ymd[4:6]
        msg = (
            f"🔄 {region} {year}년 {int(month)}월 매매 데이터 수집 중... "
            f"({idx}/{total_tasks})"
        )
        if progress:
            progress(idx / max(total_tasks, 1), msg)

        slot = (lawd_cd, deal_ymd)
        fetch_ok = False
        try:
            chunk = fetch_apt_trade_data(service_key, lawd_cd, deal_ymd)
            fetch_ok = True
            record_slot_result("매매", slot)
            if slot in refresh_slots:
                cached = drop_cache_slots(cached, {slot})
            if chunk is not None and not chunk.empty:
                chunk = chunk.copy()
                chunk["조회지역코드"] = lawd_cd
                chunk["조회계약년월"] = deal_ymd
                new_frames.append(chunk)
        except Exception as exc:
            _log_api_fetch_error(f"{region} {deal_ymd}", exc)
            if not fetch_ok:
                record_slot_result("매매", slot, exc)
            if progress:
                progress(
                    idx / max(total_tasks, 1),
                    f"오류({deal_ymd}): {exc} — 다음 월로 진행",
                )
        finally:
            if fetch_ok:
                mark_slots_fetched("sale", [slot])
                pending_slots.add(slot)
            time.sleep(API_SLEEP_SEC)

        next_lawd = tasks[idx][0] if idx < len(tasks) else None
        if next_lawd is not None and next_lawd != lawd_cd:
            _flush_sale_frames(reason=f"{region} 완료")

        if idx % 10 == 0:
            _flush_sale_frames(reason=f"{idx}/{total_tasks} 슬롯")

    _flush_sale_frames(final=True, reason="최종 병합")
    if progress:
        progress(1.0, "매매 데이터 최종 정리 중...")

    # 매매 캐시만 재처리 (평형 규칙 재적용·중복 제거 후 1회 전체 저장) — 전월세 캐시는 rent_service.update_rent_cache에서만 갱신
    reprocess_sale_cache()
    cached = load_cached_data()
    _write_crawl_version_stamp()

    if progress and total_tasks == 0:
        progress(1.0, "캐시가 최신 상태입니다. (누락·최근 2개월 확인 완료)")
    elif progress:
        progress(1.0, f"완료 - 총 {len(cached):,}건")

    return cached


def get_latest_contract_date_str(df: pd.DataFrame | None) -> str | None:
    """캐시 DataFrame에서 가장 최근 계약일자 (YYYY-MM-DD)."""
    if df is None or df.empty or "계약일자" not in df.columns:
        return None
    digits = df["계약일자"].astype(str).str.replace(r"\D", "", regex=True)
    valid = digits[digits.str.len() >= 8]
    if valid.empty:
        return None
    latest = valid.max()
    return f"{latest[:4]}-{latest[4:6]}-{latest[6:8]}"


def print_rent_collection_latest_date_debug(rent_df: pd.DataFrame | None = None) -> None:
    """전월세 수집 완료 후 stdout에 글로벌 최신 계약일 확인 로그."""
    latest = get_latest_contract_date_str(rent_df)
    if not latest:
        print(
            "✅ 글로벌 전월세 수집 완료: 캐시에 계약일자가 없어 최신 거래일을 확인할 수 없습니다.",
            flush=True,
        )
        return
    print(
        f"✅ 글로벌 전월세 수집 완료: 전체 단지 기준 최신 전월세 거래일은 {latest} 입니다.",
        flush=True,
    )


def print_collection_latest_date_debug(
    *,
    sale_df: pd.DataFrame | None = None,
    rent_df: pd.DataFrame | None = None,
) -> None:
    """수집·갱신 완료 후 stdout에 최신 실거래일 확인 로그."""
    sale_latest = get_latest_contract_date_str(sale_df)
    if sale_latest:
        print(
            f"✅ 국토부 매매 수집 완료: 최신 거래일은 {sale_latest} 입니다.",
            flush=True,
        )
    print_rent_collection_latest_date_debug(rent_df)
    if not sale_latest and not get_latest_contract_date_str(rent_df):
        print(
            "✅ 국토부 API 수집 완료: 캐시에 계약일자 데이터가 없어 최신 거래일을 확인할 수 없습니다.",
            flush=True,
        )


def run_smart_incremental_update(
    progress: ProgressCallback = None,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """누락 월 보충 + 최근 2개월 재수집 (매매·전월세)."""
    from rent_service import update_rent_cache

    def sale_progress(ratio: float, msg: str) -> None:
        if progress:
            progress(min(ratio * 0.5, 0.5), f"[매매] {msg}")

    def rent_progress(ratio: float, msg: str) -> None:
        if progress:
            progress(0.5 + min(ratio, 1.0) * 0.5, f"[전월세] {msg}")

    sale_df = update_cache(progress=sale_progress, force_rebuild=False)
    rent_df = update_rent_cache(progress=rent_progress, force_rebuild=False)
    return sale_df, rent_df


def run_backfill_update(
    lawd_codes: list[str],
    start_ymd: str,
    progress: ProgressCallback = None,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """선택한 구 × start_ymd~현재월만 매매·전월세 재수집 (기존 캐시 유지)."""
    from rent_service import update_rent_cache

    slots = build_backfill_slots(lawd_codes, start_ymd)

    def sale_progress(ratio: float, msg: str) -> None:
        if progress:
            progress(min(ratio * 0.5, 0.5), f"[매매] {msg}")

    def rent_progress(ratio: float, msg: str) -> None:
        if progress:
            progress(0.5 + min(ratio, 1.0) * 0.5, f"[전월세] {msg}")

    sale_df = update_cache(progress=sale_progress, backfill_slots=slots)
    rent_df = update_rent_cache(progress=rent_progress, backfill_slots=slots)
    return sale_df, rent_df


def prepare_dashboard_data(
    raw_df: pd.DataFrame,
    targets: list[TargetDict],
) -> pd.DataFrame:
    """대시보드용: 타겟 필터 → 단지별 평형 분류 → 차트용 컬럼 선계산."""
    if raw_df.empty:
        return raw_df
    base = normalize_raw_dataframe(raw_df)
    drop_cols = [c for c in _DERIVED_DASHBOARD_COLUMNS if c in base.columns]
    if drop_cols:
        base = base.drop(columns=drop_cols)
    # 타겟 단지를 먼저 고른 뒤, 삼부·잠실주공5 등 단지별 ㎡ 규칙을 적용
    filtered = filter_by_targets(base, targets)
    if filtered.empty:
        return filtered
    filtered = add_pyeong_columns(filtered)
    return enrich_chart_columns(filtered)


def sort_chart_labels(labels: list[str], targets: list[TargetDict]) -> list[str]:
    """DASHBOARD_ALLOWED_COMPLEX_LABELS 순 → 평형 순으로 범례/선택 목록 정렬."""
    order = getattr(config, "DASHBOARD_ALLOWED_COMPLEX_LABELS", [])
    def sort_key(label: str) -> tuple[int, float, str]:
        apt_part = label.rsplit(" (", 1)[0] if " (" in label else label
        pyeong_part = label.rsplit(" (", 1)[-1].rstrip(")") if " (" in label else ""
        try:
            apt_rank = order.index(apt_part)
        except ValueError:
            apt_rank = len(order)
        return (apt_rank, series_pyeong_rank(pyeong_part), label)

    return sorted(labels, key=sort_key)


def get_apartment_select_column(df: pd.DataFrame) -> str:
    """UI 선택용 아파트 컬럼 (표시명 우선)."""
    if "타겟명" in df.columns and df["타겟명"].notna().any():
        return "타겟명"
    return "아파트"


def default_chart_selection(
    all_labels: list[str],
    target_pyeong: list[str] | None,
    *,
    default_pyeong_groups: list[str] | None = None,
) -> list[str]:
    """
    차트 기본 선택 라벨.
    default_pyeong_groups: 초기 접속용 평형(예: ['24평형']만). None이면 target_pyeong 사용.
    """
    if not all_labels:
        return []
    groups = default_pyeong_groups if default_pyeong_groups is not None else target_pyeong
    if not groups:
        return all_labels
    # 분리 시리즈(예: 리더스원 29평)는 소속 그룹(24평형)이 선택되면 함께 기본 선택
    sep = separate_series_pyeong_map()
    selected = [
        lb
        for lb in all_labels
        if any(f"({p})" in lb for p in groups)
        or any(
            lb == f"{apt} ({p})" and g in groups
            for apt, m in sep.items()
            for p, g in m.items()
        )
    ]
    return selected or all_labels


MANWON_PER_EOK = 10_000  # 1억원 = 10,000만원


def _format_eok_label(manwon: float) -> str:
    """만원 → '35억', '35.5억' 형태 라벨."""
    eok = manwon / MANWON_PER_EOK
    if abs(eok - round(eok)) < 0.05:
        return f"{int(round(eok))}억"
    return f"{eok:.1f}억"


def _yaxis_ticks_eok(y_series: pd.Series) -> tuple[list[float], list[str], float, float]:
    """
    세로축 눈금(만원 기준 tickvals + 억 단위 ticktext)과 y축 범위를 계산합니다.
    데이터는 만원 단위 그대로 두고 라벨만 억으로 표시합니다.
    """
    import math

    y_min = float(y_series.min())
    y_max = float(y_series.max())
    span = max(y_max - y_min, MANWON_PER_EOK)

    if span <= 30_000:
        step = 5_000
    elif span <= 80_000:
        step = 10_000
    elif span <= 200_000:
        step = 50_000
    else:
        step = 100_000

    tick_start = math.floor(y_min / step) * step
    tick_end = math.ceil(y_max / step) * step
    tickvals = list(range(int(tick_start), int(tick_end) + 1, int(step)))

    while len(tickvals) > 10 and step < 500_000:
        step *= 2
        tick_start = math.floor(y_min / step) * step
        tick_end = math.ceil(y_max / step) * step
        tickvals = list(range(int(tick_start), int(tick_end) + 1, int(step)))

    ticktext = [_format_eok_label(v) for v in tickvals]
    pad = step * 0.15
    y_range = [tick_start - pad, tick_end + pad]
    return tickvals, ticktext, y_range[0], y_range[1]


def _parse_chart_label(label: str) -> tuple[str, str]:
    """'삼부 (24평형)' → ('삼부', '24평형')"""
    text = str(label).strip()
    if " (" in text and text.endswith(")"):
        apt, pyeong = text.rsplit(" (", 1)
        return apt.strip(), pyeong.rstrip(")").strip()
    return text, ""


def _floor_display(floor: object) -> str:
    text = str(floor).strip() if pd.notna(floor) else "-"
    if text in ("", "-", "nan"):
        return "-"
    return text if text.endswith("층") else f"{text}층"


def _area_display(row: pd.Series) -> str:
    m2 = row.get("전용면적(㎡)")
    pyeong = row.get("평형그룹", "")
    if pd.notna(m2):
        return f"{float(m2):.2f}㎡ ({pyeong})"
    return f"- ({pyeong})"


def cache_status() -> dict:
    from database import SALES_TABLE, cache_storage_status

    months = generate_month_range(get_data_start_ymd())
    lawd_codes = _as_list(config.LAWD_CD)
    total_slots = len(months) * len(lawd_codes)
    filled = get_filled_slot_count("sale")
    period = (
        f"{get_data_start_ymd()[:4]}.{get_data_start_ymd()[4:6]} ~ "
        f"{months[-1][:4]}.{months[-1][4:6]}"
        if months
        else ""
    )
    storage = cache_storage_status(SALES_TABLE)
    return {
        "exists": storage["exists"],
        "rows": storage["rows"],
        "filled_slots": filled,
        "total_slots": total_slots,
        "period": period,
        "path": storage["path"],
    }
