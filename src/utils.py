from pathlib import Path
import json
import re

BASE_DIR = Path(__file__).parent.parent
RESOURCE_DIR = BASE_DIR / "resources"

def get_resource_path(filename: str) -> Path:
    file_path = RESOURCE_DIR / filename
    if not file_path.exists():
        raise FileNotFoundError(f"Resource file not found: {file_path}")
    return file_path

def read_resource_text(filename: str, encoding: str = "utf-8") -> str:
    return get_resource_path(filename).read_text(encoding=encoding)

def read_resource_json(filename: str, encoding: str = "utf-8") -> dict | list:
    with open(get_resource_path(filename), 'r', encoding=encoding) as f:
        return json.load(f)

GAME_ITEMS = read_resource_json("game_items.json")

# 数据里的代码名带前缀，资源库的 key 不带
CARD_PREFIX = "CARD."
RELIC_PREFIX = "RELIC."

# 原版的幕；出现别的 id 说明有其它 Mod 改动了幕结构
VANILLA_ACTS = ("ACT.OVERGROWTH", "ACT.UNDERDOCKS", "ACT.HIVE", "ACT.GLORY")
VANILLA_FIRST_ACTS = ("ACT.OVERGROWTH", "ACT.UNDERDOCKS")
def _strip_prefix(item_id: str, prefix: str) -> str:
    return item_id[len(prefix):] if item_id.startswith(prefix) else item_id

def normalize_card_id(card_id: str) -> str:
    return _strip_prefix(card_id, CARD_PREFIX)

def normalize_relic_id(relic_id: str) -> str:
    return _strip_prefix(relic_id, RELIC_PREFIX)

def is_known_card(card_id: str) -> bool:
    """代码名能否翻成中文名（不论来自原版还是别的 Mod）。查不到即视为可能被 Mod 干扰。"""
    return normalize_card_id(card_id) in GAME_ITEMS["cards"]

def is_known_relic(relic_id: str) -> bool:
    """同 is_known_card，用于遗物。"""
    return normalize_relic_id(relic_id) in GAME_ITEMS["relics"]

def get_card(id: str, upgrades: int = 0, need_lexninja_card: bool = True) -> dict | None:
    cards: dict = GAME_ITEMS["cards"]
    id = normalize_card_id(id)
    if upgrades != 0:
        id += "_upgrades_" + str(upgrades)
    result = cards.get(id)
    if result is None:
        return None
    if need_lexninja_card and result.get("mod") != "LexNinja2":
        return None
    return result

def is_valid_acts(acts: list[str]) -> bool:
    # 中途死亡/放弃时只记录到打过的那一幕，所以不要求满 3 幕；
    # 只校验“都是原版幕”且顺序是原版顺序的前缀（标准/极速/恐惧一致）。
    if not acts or len(acts) > 3 or acts[0] not in VANILLA_FIRST_ACTS:
        return False
    return list(acts[1:]) == ["ACT.HIVE", "ACT.GLORY"][: len(acts) - 1]

def extract_lexninja2_version(version_str: str) -> str:
    base = version_str.split("+")[0]
    if '-beta-0' in base:
        return base.split('-beta')[0] + '-beta'
    return base

def parse_version(version: str) -> tuple[int, int, int] | None:
    match = re.match(r'^(\d+)\.(\d+)\.(\d+)', version)
    if not match:
        return None
    return tuple(int(part) for part in match.groups())
