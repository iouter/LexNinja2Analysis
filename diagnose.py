"""诊断脚本：PostHog 里到底还剩多少 run_history.completed 事件。

用来区分两种情况：
  A. PostHog 仍然保留着历史事件，只是 /events/ 接口没有把老数据返回 → 需要按时间窗口拉取
  B. PostHog 的保留期已把老事件清掉了 → 历史数据无法找回（只能靠本地/artifact 里的 data.db）

用法：
  $env:POSTHOG_API_KEY="phx_..."; $env:POSTHOG_PROJECT_ID="12345"
  uv run python diagnose.py
"""

import os
import sys

import requests

API_KEY = os.environ.get("POSTHOG_API_KEY")
PROJECT_ID = os.environ.get("POSTHOG_PROJECT_ID")
EVENT = "run_history.completed"

if not API_KEY or not PROJECT_ID:
    print("缺少 POSTHOG_API_KEY 或 POSTHOG_PROJECT_ID 环境变量")
    sys.exit(1)

BASE = f"https://us.posthog.com/api/projects/{PROJECT_ID}"
HEADERS = {"Authorization": f"Bearer {API_KEY}", "Accept": "application/json"}


def show_retention() -> None:
    try:
        project = requests.get(f"{BASE}/", headers=HEADERS, timeout=30).json()
    except Exception as exc:  # noqa: BLE001
        print(f"读取项目信息失败: {exc}")
        return
    retention = project.get("effective_data_retention_days") or project.get("data_retention_days")
    print(f"项目保留期: {retention} 天（None = 使用套餐默认值）")


def hogql_counts() -> bool:
    query = (
        "select toStartOfDay(timestamp) as day, count() as c "
        f"from events where event = '{EVENT}' "
        "group by day order by day desc limit 400"
    )
    response = requests.post(
        f"{BASE}/query/",
        headers=HEADERS,
        json={"query": {"kind": "HogQLQuery", "query": query}},
        timeout=120,
    )
    if response.status_code >= 400:
        print(f"HogQL 查询不可用（{response.status_code}）：{response.text[:200]}")
        return False

    rows = response.json().get("results") or []
    if not rows:
        print("HogQL: 一条事件都没有")
        return True

    total = sum(row[1] for row in rows)
    print(f"HogQL: 共 {total} 条事件，分布在 {len(rows)} 天")
    print(f"  最早: {rows[-1][0]}")
    print(f"  最晚: {rows[0][0]}")
    print("  最近 10 天：")
    for day, count in rows[:10]:
        print(f"    {day}  {count}")
    return True


def paged_month_counts() -> None:
    """HogQL 不可用时的退路：按月用 /events/ 逐页数，确认老事件是否还能取到。"""
    print("按月统计（/events/ 接口）：")
    for year in (2026, 2025):
        for month in range(1, 13):
            after = f"{year}-{month:02d}-01"
            before = f"{year + (month == 12)}-{month % 12 + 1:02d}-01"
            offset = 0
            count = 0
            while True:
                response = requests.get(
                    f"{BASE}/events/",
                    headers=HEADERS,
                    params={
                        "event": EVENT,
                        "after": after,
                        "before": before,
                        "limit": 1000,
                        "offset": offset,
                    },
                    timeout=120,
                )
                if response.status_code >= 400:
                    print(f"  {after} 查询失败：{response.status_code} {response.text[:120]}")
                    break
                results = response.json().get("results") or []
                count += len(results)
                if len(results) < 1000:
                    break
                offset += len(results)
            if count:
                print(f"  {after[:7]}: {count}")


def main() -> None:
    show_retention()
    print()
    if not hogql_counts():
        print()
        paged_month_counts()
    print()
    print("判读：")
    print("  · 若上面能看到好几个月的历史，但 main.py 只拉到几十条 → 是拉取接口的时间窗口问题，需要按 after/before 分段拉取")
    print("  · 若只有最近几天 → PostHog 保留期已清掉历史，只能从 data.db 备份恢复")


if __name__ == "__main__":
    main()
