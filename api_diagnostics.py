"""
국토부 API 원본 진단 — 사이트 필터를 거치기 전 거래를 그대로 받아
단지명·법정동·전용면적과 사이트 인식 여부(단지명 불일치 / 면적 제외 / 인식)를 확인합니다.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from typing import Any

import pandas as pd

import data_service as ds
import rent_service as rs

SILV_API_URL = (
    "http://apis.data.go.kr/1613000/RTMSDataSvcSilvTrade/"
    "getRTMSDataSvcSilvTrade"
)

# 구분 → (API 주소, XML item 파서)
DIAG_SOURCES: dict[str, tuple[str, Callable[[Any], dict[str, str]]]] = {
    "매매": (ds.API_URL, ds._item_to_row),
    "전월세": (rs.RENT_API_URL, rs._item_to_row),
    "분양권": (SILV_API_URL, ds._item_to_row),
}


def _norm(text: object) -> str:
    return re.sub(r"\s+", "", str(text or ""))


def fetch_raw_rows(
    kind: str,
    service_key: str,
    lawd_cd: str,
    deal_ymd: str,
    page_size: int = 1000,
) -> list[dict[str, str]]:
    """사이트 분류·필터 없이 API 원본 행 전체. 실패 시 ApiFetchError."""
    url, parser = DIAG_SOURCES[kind]
    rows: list[dict[str, str]] = []
    page_no = 1
    while page_no <= ds.API_MAX_PAGES:
        params = {
            "serviceKey": service_key,
            "LAWD_CD": lawd_cd,
            "DEAL_YMD": deal_ymd,
            "pageNo": page_no,
            "numOfRows": page_size,
        }
        response = ds._requests_get_with_retries(url, params, context=f"diag {kind} {lawd_cd}/{deal_ymd}")
        if response is None:
            raise ds.ApiFetchError("응답 없음(시간 초과·연결 실패)")
        if response.status_code == 403:
            raise ds.ApiFetchError("권한 없음(403) — 공공데이터포털 활용 신청 필요")
        root = ds._parse_api_xml_root(response.content, context=f"diag {kind}")
        if root is None:
            raise ds.ApiFetchError("응답 해석 실패")
        auth_error = ds._text(root.find(".//returnAuthMsg"))
        if auth_error:
            raise ds.ApiFetchError(f"인증키 오류: {auth_error}")
        result_code = ds._text(root.find(".//resultCode"))
        if result_code and result_code not in ds.API_OK_RESULT_CODES:
            raise ds.ApiFetchError(f"API 오류 ({result_code}): {ds._text(root.find('.//resultMsg'))}")
        items = root.findall(".//item") or []
        if not items:
            break
        rows.extend(parser(item) for item in items)
        total = ds._safe_parse_int(ds._text(root.find(".//totalCount")))
        if (total is not None and page_no * page_size >= total) or len(items) < page_size:
            break
        page_no += 1
        time.sleep(ds.API_SLEEP_SEC)
    return rows


def site_recognition(kind: str, row: dict[str, str]) -> str:
    """사이트가 이 거래를 어떻게 처리하는지: '인식(32평)' / '단지명 불일치' / '면적 제외'."""
    if not ds.row_matches_crawl_target(row):
        return "단지명 불일치"
    dong = ds._safe_str(row.get("법정동", ""))
    apt = ds._safe_str(row.get("아파트", ""))
    m2 = ds._parse_area_m2(row.get("전용면적(㎡)"))
    if m2 is None:
        return "면적 제외"
    group = ds.assign_pyeong_group_for_cache(m2, dong=dong, apt=apt)
    if group is None:
        return "면적 제외"
    display = ds.area_m2_to_pyeong_string(m2, dong=dong, apt=apt) or group
    return f"인식({display})"


def diagnose_complex_names(
    lawd_cd: str,
    months: list[str],
    *,
    dong_keyword: str,
    name_keyword: str,
    kinds: list[str],
    service_key: str,
    progress: Callable[[float, str], None] | None = None,
) -> tuple[pd.DataFrame, list[str]]:
    """
    선택 구·월의 API 원본에서 법정동·단지명 키워드에 맞는 거래를 모아 단지명별로 요약.
    반환: (요약표, 오류 메시지 목록)
    """
    dong_kw = _norm(dong_keyword)
    name_kw = _norm(name_keyword)
    records: list[dict[str, object]] = []
    errors: list[str] = []
    tasks = [(kind, ym) for kind in kinds for ym in months]
    for idx, (kind, ym) in enumerate(tasks, start=1):
        if progress:
            progress(idx / max(len(tasks), 1), f"{kind} {ym[:4]}.{ym[4:]} 조회 중... ({idx}/{len(tasks)})")
        try:
            rows = fetch_raw_rows(kind, service_key, lawd_cd, ym)
        except Exception as exc:
            errors.append(f"{kind} {ym[:4]}.{ym[4:]}: {exc}")
            continue
        for row in rows:
            dong = _norm(row.get("법정동"))
            apt = _norm(row.get("아파트"))
            if dong_kw and dong_kw not in dong:
                continue
            if name_kw and name_kw not in apt:
                continue
            records.append(
                {
                    "구분": kind,
                    "단지명(API)": row.get("아파트", ""),
                    "법정동": row.get("법정동", ""),
                    "전용면적(㎡)": ds._parse_area_m2(row.get("전용면적(㎡)")),
                    "계약년월": ym,
                    "사이트 처리": site_recognition(kind, row),
                }
            )
    if not records:
        return pd.DataFrame(), errors

    df = pd.DataFrame(records)
    summary = (
        df.groupby(["구분", "단지명(API)", "법정동"], dropna=False)
        .agg(
            건수=("계약년월", "size"),
            최근계약월=("계약년월", "max"),
            전용면적=("전용면적(㎡)", lambda s: ", ".join(f"{v:g}" for v in sorted(s.dropna().round(2).unique()))),
            사이트처리=("사이트 처리", lambda s: " · ".join(f"{k} {v}건" for k, v in s.value_counts().items())),
        )
        .reset_index()
        .rename(columns={"전용면적": "전용면적(㎡)", "사이트처리": "사이트 처리", "최근계약월": "최근 계약월"})
        .sort_values(["구분", "건수"], ascending=[True, False])
    )
    summary["최근 계약월"] = summary["최근 계약월"].map(lambda ym: f"{ym[:4]}.{ym[4:]}")
    return summary, errors
