import time
import random
import requests
from typing import Any, Dict, List, Optional, Tuple

BASE_URL = "https://assessment.ksensetech.com/api"
API_KEY = "ak_3b9e8b53e7a046814086f9e5b8921e7d76ec1cebf83e63c5"

HEADERS = {"x-api-key": API_KEY, "Accept": "application/json"}

def request_with_retry(method: str, url: str, **kwargs) -> requests.Response:
    """
    Retries for:
      - 429 rate limit
      - 500/503 intermittent failures
      - network errors
    Uses exponential backoff + jitter.
    """
    max_attempts = 8
    base_sleep = 0.6

    for attempt in range(1, max_attempts + 1):
        try:
            resp = requests.request(method, url, timeout=15, **kwargs)
            if resp.status_code in (429, 500, 503):
                sleep_s = base_sleep * (2 ** (attempt - 1)) + random.uniform(0, 0.35)
                time.sleep(min(sleep_s, 8.0))
                continue
            resp.raise_for_status()
            return resp
        except (requests.RequestException,) as e:
            if attempt == max_attempts:
                raise
            sleep_s = base_sleep * (2 ** (attempt - 1)) + random.uniform(0, 0.35)
            time.sleep(min(sleep_s, 8.0))

    raise RuntimeError("Unreachable")

def safe_float(x: Any) -> Optional[float]:
    if x is None:
        return None
    if isinstance(x, (int, float)):
        return float(x)
    if isinstance(x, str):
        s = x.strip()
        if s == "":
            return None
        try:
            return float(s)
        except ValueError:
            return None
    return None

def safe_int(x: Any) -> Optional[int]:
    if x is None:
        return None
    if isinstance(x, bool):
        return None
    if isinstance(x, int):
        return x
    if isinstance(x, float):
        if x.is_integer():
            return int(x)
        return None
    if isinstance(x, str):
        s = x.strip()
        if s == "":
            return None
        try:
            # allow "45", "45.0"
            f = float(s)
            if f.is_integer():
                return int(f)
            return None
        except ValueError:
            return None
    return None

def parse_bp(bp: Any) -> Tuple[Optional[int], Optional[int]]:
    """
    Returns (systolic, diastolic) or (None, None) if invalid/missing.
    Invalid examples: "150/", "/90", "N/A", "INVALID", "", None
    """
    if bp is None:
        return (None, None)
    if not isinstance(bp, str):
        return (None, None)
    s = bp.strip()
    if s == "" or "/" not in s:
        return (None, None)

    left, right = s.split("/", 1)
    left = left.strip()
    right = right.strip()
    if left == "" or right == "":
        return (None, None)

    try:
        sys = int(left)
        dia = int(right)
        return (sys, dia)
    except ValueError:
        return (None, None)

def bp_score(bp: Any) -> Tuple[int, bool]:
    """
    Returns (score, is_valid)
    """
    sys, dia = parse_bp(bp)
    if sys is None or dia is None:
        return (0, False)

    # stage evaluation (use higher risk if split)
    # Normal: sys < 120 and dia < 80
    if sys < 120 and dia < 80:
        return (1, True)
    # Elevated: 120-129 and dia < 80
    if 120 <= sys <= 129 and dia < 80:
        return (2, True)
    # Stage 2: sys >= 140 or dia >= 90
    if sys >= 140 or dia >= 90:
        return (4, True)
    # Stage 1: sys 130-139 or dia 80-89
    if (130 <= sys <= 139) or (80 <= dia <= 89):
        return (3, True)

    # If it doesn't match any band (rare edge), treat as valid but safe:
    return (0, True)

def temp_score(temp: Any) -> Tuple[int, bool, Optional[float]]:
    """
    Returns (score, is_valid, numeric_temp)
    """
    t = safe_float(temp)
    if t is None:
        return (0, False, None)

    if t <= 99.5:
        return (0, True, t)
    if 99.6 <= t <= 100.9:
        return (1, True, t)
    if t >= 101.0:
        return (2, True, t)

    # gap between 99.5 and 99.6 can't happen with 1-decimal inputs,
    # but handle defensively:
    return (0, True, t)

def age_score(age: Any) -> Tuple[int, bool]:
    """
    Returns (score, is_valid)
    """
    a = safe_int(age)
    if a is None:
        return (0, False)

    if a < 40:
        return (1, True)
    if 40 <= a <= 65:
        return (1, True)
    if a > 65:
        return (2, True)
    return (0, True)

def fetch_all_patients(limit: int = 20) -> List[Dict[str, Any]]:
    patients: List[Dict[str, Any]] = []
    page = 1

    while True:
        url = f"{BASE_URL}/patients"
        resp = request_with_retry("GET", url, headers=HEADERS, params={"page": page, "limit": limit})
        payload = resp.json()

        data = payload.get("data", [])
        if isinstance(data, list):
            patients.extend(data)

        pagination = payload.get("pagination", {}) or {}
        has_next = pagination.get("hasNext", False)

        if not has_next:
            break
        page += 1

        # small pacing to reduce 429 probability
        time.sleep(0.15)

    return patients

def build_alert_lists(patients: List[Dict[str, Any]]) -> Dict[str, List[str]]:
    high_risk = set()
    fever = set()
    dq = set()

    for p in patients:
        pid = p.get("patient_id")
        if not pid:
            # if patient_id missing, can't submit it; skip
            continue

        bp_sc, bp_valid = bp_score(p.get("blood_pressure"))
        t_sc, t_valid, t_val = temp_score(p.get("temperature"))
        a_sc, a_valid = age_score(p.get("age"))

        total = bp_sc + t_sc + a_sc

        # high risk
        if total >= 4:
            high_risk.add(pid)

        # fever list: temp >= 99.6 only if valid numeric
        if t_valid and t_val is not None and t_val >= 99.6:
            fever.add(pid)

        # data quality issues: ANY invalid among BP/Age/Temp
        if (not bp_valid) or (not t_valid) or (not a_valid):
            dq.add(pid)

    # sort for stable output
    return {
        "high_risk_patients": sorted(high_risk),
        "fever_patients": sorted(fever),
        "data_quality_issues": sorted(dq),
    }

def submit_results(results: Dict[str, List[str]]) -> Dict[str, Any]:
    url = f"{BASE_URL}/submit-assessment"
    headers = {"x-api-key": API_KEY, "Content-Type": "application/json"}
    resp = request_with_retry("POST", url, headers=headers, json=results)
    return resp.json()

if __name__ == "__main__":
    patients = fetch_all_patients(limit=20)
    results = build_alert_lists(patients)

    print("Counts:")
    print("High risk:", len(results["high_risk_patients"]))
    print("Fever:", len(results["fever_patients"]))
    print("Data quality:", len(results["data_quality_issues"]))

    # Submit (comment out if you only want to test locally)
    submission_response = submit_results(results)
    print("\nSubmission response:")
    print(submission_response)
