"""业务路由汇总：通用资源路由按模块 key 分派，砼班次签收等专属路由优先注册。"""
from __future__ import annotations

from app.routers import resource, signoff

# 专属路由必须在通用 /api/{module}/{entry_id} 之前，
# 否则 /api/concrete/signoff 会被当成 entry_id="signoff" 触发 int 校验 422。
ROUTERS = [signoff, resource]
