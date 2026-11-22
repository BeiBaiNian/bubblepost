"""Date filters and versioned selections shared by the content list and deletion screen."""
from __future__ import annotations

import re
import urllib.parse
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from .content_store import CONTENT_PAGE_SIZE


@dataclass
class ContentFilters:
    start: str
    end: str
    status: str
    page: int

    @classmethod
    def read(cls, params: dict[str, list[str]]) -> ContentFilters:
        try:
            page = max(1, int(params.get("page", ["1"])[0]))
        except ValueError:
            page = 1
        return cls(*(params.get(key, [""])[0] for key in ("from", "to", "status")), page)

    def bounds(self) -> tuple[float | None, float | None]:
        if self.status not in ("", "ready"):
            raise ValueError("请选择有效的内容状态")
        try:
            dates = []
            for value in (self.start, self.end):
                if value and not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
                    raise ValueError()
                dates.append(date.fromisoformat(value) if value else None)
            first, last = dates
            start = datetime.combine(first, time.min).timestamp() if first else None
            end = datetime.combine(last + timedelta(days=1), time.min).timestamp() if last else None
        except (ValueError, OverflowError, OSError) as exc:
            raise ValueError("收录日期无效，请使用有效的年、月、日") from exc
        if first and last and first > last:
            raise ValueError("开始日期不能晚于结束日期")
        return start, end

    def query(self, token: str, **overrides) -> str:
        fields = {"token": token, "from": self.start, "to": self.end, "status": self.status,
                  "page": self.page, **overrides}
        return urllib.parse.urlencode({k: v for k, v in fields.items() if v})


def selected_versions(form: dict[str, list[str]]) -> dict[int, str]:
    selected = {}
    for value in form.get("selected", []):
        match = re.fullmatch(r"([1-9][0-9]{0,18}):([0-9a-f]{64})", value)
        if not match or int(match[1]) > 2**63 - 1:
            raise ValueError("勾选信息无效，请重新选择")
        item_id, version = int(match[1]), match[2]
        if selected.setdefault(item_id, version) != version:
            raise ValueError("同一记录出现不同版本，请重新选择")
        if len(selected) > CONTENT_PAGE_SIZE:
            raise ValueError(f"一次最多删除 {CONTENT_PAGE_SIZE} 条内容")
    if not selected:
        raise ValueError("请先勾选要删除的内容")
    return selected
