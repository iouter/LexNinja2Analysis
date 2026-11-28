import requests
import time
import logging
import json
import os
from datetime import datetime, timedelta, timezone
from typing import Optional, List, Dict, Iterator, Tuple
from src.compress import compress_run
from src.db import insert_run, init_db, get_run_count

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

# /events/ 默认只返回最近 24 小时，必须显式传 after/before，否则每次只能拿到当天的数据
FETCH_WINDOW_DAYS = int(os.environ.get("FETCH_WINDOW_DAYS", "7"))
FETCH_LOOKBACK_DAYS = int(os.environ.get("FETCH_LOOKBACK_DAYS", "400"))
# 增量运行时，连续这么多个窗口都没有新数据就认为已追平；空库或 FETCH_FULL=1 时会扫满整个回溯范围
MAX_IDLE_WINDOWS = 3

def _iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")

def iter_time_windows(
    until: datetime, lookback_days: int, window_days: int
) -> Iterator[Tuple[datetime, datetime]]:
    """按时间窗口切分 [until - lookback_days, until)，由旧到新。"""
    if window_days <= 0:
        raise ValueError("window_days must be positive")
    start = until - timedelta(days=lookback_days)
    cursor = start
    while cursor < until:
        nxt = min(cursor + timedelta(days=window_days), until)
        yield cursor, nxt
        cursor = nxt

def fetch_events(api_key: str, project_id: str, limit: int = 1000, offset: int = 0,
                 after: Optional[str] = None, before: Optional[str] = None,
                 retries: int = 3) -> List[Dict]:
    url = f"https://us.posthog.com/api/projects/{project_id}/events/"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
        "Accept-Charset": "utf-8",
    }
    params = {
        "event": "run_history.completed",
        "limit": limit,
        "offset": offset
    }
    if after:
        params["after"] = after
    if before:
        params["before"] = before

    for attempt in range(1, retries + 1):
        try:
            logging.debug(f"请求 offset={offset}, limit={limit}, after={after}, before={before} (尝试 {attempt}/{retries})")
            response = requests.get(url, headers=headers, params=params, timeout=60)
            response.encoding = 'utf-8'
            response.raise_for_status()
            data = response.json()
            return data.get('results', [])
        except requests.exceptions.Timeout:
            logging.warning(f"请求超时 (尝试 {attempt}/{retries})")
            if attempt == retries:
                raise
            wait_time = 2 ** (attempt - 1)
            logging.info(f"等待 {wait_time} 秒后重试...")
            time.sleep(wait_time)
        except requests.exceptions.RequestException as e:
            logging.warning(f"请求异常: {e} (尝试 {attempt}/{retries})")
            if attempt == retries:
                raise
            wait_time = 2 ** (attempt - 1)
            logging.info(f"等待 {wait_time} 秒后重试...")
            time.sleep(wait_time)

    return []


def extract_raw_run_data(event: Dict) -> Optional[Dict]:
    """
    从 PostHog 事件提取 raw_data。
    直接复制 properties 中的所有字段，并补充 applicant_payload 和 private_contributions。
    """
    properties = event.get('properties', {})
    if not properties:
        logging.warning("事件缺少 properties 字段")
        return None

    # ---- 提取 applicant_payload ----
    applicant_payload = None
    if 'payload' in properties:
        payload = properties['payload']
        if isinstance(payload, dict) and 'applicant_payload' in payload:
            applicant_payload = payload['applicant_payload']
    elif 'applicant_payload' in properties:
        applicant_payload = properties['applicant_payload']

    if not applicant_payload:
        logging.warning("未找到 applicant_payload")
        return None

    if isinstance(applicant_payload, str):
        try:
            applicant_payload = json.loads(applicant_payload)
        except:
            logging.warning("applicant_payload 不是有效 JSON")
            return None

    if not isinstance(applicant_payload, dict):
        logging.warning(f"applicant_payload 不是 dict，类型: {type(applicant_payload)}")
        return None

    # 检查 run_history 是否存在
    if applicant_payload.get('run_history') is None:
        logging.warning("applicant_payload 中缺少 run_history")
        return None

    # ---- 提取 private_contributions ----
    private_contributions = {}
    if 'payload' in properties and isinstance(properties['payload'], dict):
        private_contributions = properties['payload'].get('private_contributions', {})
    if not private_contributions and 'private_contributions' in properties:
        private_contributions = properties['private_contributions']

    if isinstance(private_contributions, str):
        try:
            private_contributions = json.loads(private_contributions)
        except:
            private_contributions = {}

    # ---- 构建 raw_data：直接复制 properties，再补充两个字段 ----
    raw_data = dict(properties)  # 复制所有 properties 字段
    raw_data['applicant_payload'] = applicant_payload
    raw_data['private_contributions'] = private_contributions

    # 必须存在 game_version，否则不是有效对局
    if raw_data.get('game_version') is None:
        logging.warning("缺少 game_version，跳过")
        return None

    return raw_data


def _ingest_events(conn, events: List[Dict]) -> int:
    """把一页事件写库，返回新增条数。"""
    inserted_count = 0
    for ev in events:
        event_id = ev.get('id')
        if not event_id:
            logging.warning("事件缺少 id，跳过")
            continue

        raw_data = extract_raw_run_data(ev)
        if raw_data is None:
            continue

        compressed = compress_run(raw_data)
        if compressed is None:
            continue

        if insert_run(conn, event_id, compressed):
            inserted_count += 1
    return inserted_count


def fetch_new_runs(db_path: str, api_key: str, project_id: str, max_fetch: Optional[int] = None,
                   lookback_days: Optional[int] = None, window_days: Optional[int] = None) -> int:
    """
    按时间窗口从 PostHog 拉取对局。

    只请求 /events/ 而不带 after 时，接口默认只返回最近 24 小时；因此这里显式分窗口拉取：
    空库（或 FETCH_FULL=1）会扫满整个回溯区间，用于补历史；平时增量运行则遇到连续几个
    没有新数据的窗口就停，避免每次都翻几百个窗口。
    """
    lookback_days = FETCH_LOOKBACK_DAYS if lookback_days is None else lookback_days
    window_days = FETCH_WINDOW_DAYS if window_days is None else window_days

    conn = init_db(db_path)
    total_fetched = 0
    new_count = 0

    existing = get_run_count(conn)
    scan_all = existing == 0 or os.environ.get("FETCH_FULL") == "1"

    now = datetime.now(timezone.utc)
    windows = list(iter_time_windows(now, lookback_days, window_days))
    logging.info(
        f"数据库现有 {existing} 条；回溯 {lookback_days} 天，按 {window_days} 天切分为 {len(windows)} 个窗口"
        f"{'（全量扫描）' if scan_all else '（增量：连续无新数据即停）'}"
    )

    idle_windows = 0
    try:
        for after_dt, before_dt in reversed(windows):
            window_new = 0
            window_fetched = 0
            offset = 0

            while True:
                remaining = None if max_fetch is None else max_fetch - total_fetched
                if remaining is not None and remaining <= 0:
                    break
                limit = 1000 if remaining is None else min(1000, remaining)

                try:
                    events = fetch_events(
                        api_key, project_id,
                        limit=limit, offset=offset,
                        after=_iso(after_dt), before=_iso(before_dt),
                    )
                except Exception as e:
                    logging.error(f"获取事件失败（{_iso(after_dt)} ~ {_iso(before_dt)}）: {e}")
                    events = []

                if not events:
                    break

                window_fetched += len(events)
                window_new += _ingest_events(conn, events)
                total_fetched += len(events)

                if len(events) < limit:
                    break
                offset += len(events)
                time.sleep(0.5)

            new_count += window_new
            if window_fetched:
                logging.info(
                    f"窗口 {_iso(after_dt)[:10]} ~ {_iso(before_dt)[:10]}: "
                    f"事件 {window_fetched}，新增 {window_new}"
                )

            if window_new == 0:
                idle_windows += 1
                if not scan_all and idle_windows >= MAX_IDLE_WINDOWS:
                    logging.info(f"连续 {idle_windows} 个窗口无新数据，已追平历史记录，停止拉取")
                    break
            else:
                idle_windows = 0

            if max_fetch is not None and total_fetched >= max_fetch:
                break
    finally:
        conn.close()

    logging.info(f"本轮共处理 {total_fetched} 条事件，新增 {new_count} 条")
    return new_count
