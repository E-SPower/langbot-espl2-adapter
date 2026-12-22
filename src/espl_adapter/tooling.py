"""Inactive-field tool bridge.

The adapter plays the *caller* side of the ESPL v3 tool protocol: after the
gateway's ``connected`` handshake it immediately publishes the 25 built-in
inactive-field tools via a ``tool_catalog`` frame, caches any catalog the
gateway pushes down, and can invoke gateway tools with
:meth:`ToolBridge.call_tool` — sending ``tool_call`` and awaiting the matching
``tool_result`` by ``call_id``.

The catalog mirrors ``DefaultESPL2Tools`` + ``DefaultXianYuTools`` +
``DefaultTaoBaoTools`` in ``E-SP-Line2/internal/protocol/v3/tool.go``:
7 base e-commerce tools + 12 XianYuApis-compatible ones (9 HTTP + 3 lwp) +
6 TaoBaoApis-compatible ones, 25 in total.

Nothing here opens a socket; it only speaks to an
:class:`~espl_adapter.transport.EsplConnection`.
"""

from __future__ import annotations

import asyncio
from typing import Any, Final, Iterable, Mapping

from . import protocol

_QUERY_ONLY: Final = protocol.TOOL_CATEGORY_QUERY_ONLY
_QUERY_ACTION: Final = protocol.TOOL_CATEGORY_QUERY_ACTION


def _param(
    name: str,
    type_: str = "string",
    description: str = "",
    *,
    required: bool = False,
    default: Any = None,
    enum: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Build one tool parameter declaration (``ToolParameter`` in Go)."""

    param: dict[str, Any] = {"name": name, "type": type_, "description": description}
    if required:
        param["required"] = True
    if default is not None:
        param["default"] = default
    if enum is not None:
        param["enum"] = list(enum)
    return param


def _tool(
    name: str,
    category: str,
    description: str,
    *,
    semantic_id: str = "",
    parameters: Iterable[dict[str, Any]] = (),
    returns: str = "",
    platform: str = "",
    require_confirm: bool = False,
) -> dict[str, Any]:
    """Build one tool definition (``ToolDefinition`` in Go)."""

    tool: dict[str, Any] = {
        "name": name,
        "semantic_id": semantic_id or name,
        "category": category,
        "description": description,
        "parameters": list(parameters),
        "enabled": True,
    }
    if returns:
        tool["returns"] = returns
    if platform:
        tool["platform"] = platform
    if require_confirm:
        tool["require_confirm"] = True
    return tool


#: The 25 inactive-field tools this adapter declares. Side-effecting tools are
#: ``query_action`` and carry ``require_confirm`` so the gateway enforces
#: ``confirm=true`` before executing them.
ESPL_TOOL_DEFINITIONS: Final[list[dict[str, Any]]] = [
    # ── Base e-commerce catalog (7) ────────────────────────────────────────
    _tool(
        "get_product",
        _QUERY_ONLY,
        "查询商品详情：名称、简介、图片、价格、规格、库存。",
        parameters=[
            _param("item_id", description="商品 ID（item_id）", required=True),
            _param("with_images", "boolean", "是否返回图片列表", default=True),
            _param("with_description", "boolean", "是否返回详细简介", default=True),
        ],
        returns="ProductDetail{ item_id,title,description,images[],price,specs[],stock,rating,review_count }",
    ),
    _tool(
        "get_product_list",
        _QUERY_ONLY,
        "查询/搜索商品列表。",
        parameters=[
            _param("keyword", description="搜索关键词"),
            _param("category", description="分类"),
            _param("page", "number", "页码（从 1 开始）", default=1),
            _param("page_size", "number", "每页数量", default=20),
        ],
        returns="ProductList{ total, items[] }",
    ),
    _tool(
        "get_order",
        _QUERY_ONLY,
        "查询订单信息：状态、金额、商品明细、支付信息。",
        parameters=[
            _param("order_id", description="订单号", required=True),
            _param("with_items", "boolean", "是否返回商品明细", default=True),
        ],
        returns="OrderDetail{ order_id,status,amount,items[],payment,buyer_info,seller_info }",
    ),
    _tool(
        "get_logistics",
        _QUERY_ONLY,
        "查询物流/发货信息：物流单号、承运商、轨迹。",
        parameters=[
            _param("order_id", description="订单号", required=True),
            _param("tracking_no", description="物流单号（可选，优先使用）"),
        ],
        returns="LogisticsInfo{ order_id,tracking_no,carrier,status,traces[] }",
    ),
    _tool(
        "ship_order",
        _QUERY_ACTION,
        "对订单发货并回填物流单号（有副作用）。",
        parameters=[
            _param("order_id", description="订单号", required=True),
            _param("tracking_no", description="物流单号", required=True),
            _param("carrier", description="承运商代码（如 sf, yto, zto）"),
        ],
        returns="Shipping{ method,tracking_no,carrier,shipped_at }",
        require_confirm=True,
    ),
    _tool(
        "update_order",
        _QUERY_ACTION,
        "更新订单状态（如取消、退款、确认收货，有副作用）。",
        parameters=[
            _param("order_id", description="订单号", required=True),
            _param(
                "status",
                description="目标状态",
                required=True,
                enum=["cancelled", "refunded", "delivered"],
            ),
            _param("remark", description="备注"),
        ],
        returns="OrderInfo{ order_id,status,updated_at }",
        require_confirm=True,
    ),
    _tool(
        "get_activity",
        _QUERY_ONLY,
        "查询活动/事件信息（促销、秒杀、平台活动）。",
        parameters=[
            _param("activity_id", description="活动 ID"),
            _param("item_id", description="关联商品 ID"),
        ],
        returns="ActivityEvent{ event_type,activity_id,item_id,start_at,end_at,data }",
    ),
    # ── XianYuApis-compatible HTTP tools (9) ───────────────────────────────
    _tool(
        "publish_item",
        _QUERY_ACTION,
        "发布闲鱼商品（含标题、简介、图片、价格、运费、分类、地址）。",
        parameters=[
            _param("title", description="商品标题", required=True),
            _param("description", description="商品简介", required=True),
            _param(
                "images",
                "array",
                "图片列表 imageInfoDOList[]（url/width/height）",
                required=True,
            ),
            _param("price_in_cent", "number", "价格（分）", required=True),
            _param("orig_price_in_cent", "number", "原价（分）"),
            _param("quantity", "number", "库存数量", default=1),
            _param("freebies", "boolean", "是否包含赠品", default=False),
            _param("item_type_str", description="商品类型，默认 b", default="b"),
            _param("simple_item", "boolean", "是否为简单商品", default=True),
            _param("unique_code", description="幂等唯一码"),
            _param("source_id", description="来源 ID（sourceId）"),
            _param("bizcode", description="业务码"),
            _param("publish_scene", description="发布场景 publishScene"),
            _param(
                "item_cat",
                "object",
                "分类 itemCatDTO{catId,catName,channelCatId,tbCatId}",
            ),
            _param(
                "item_addr",
                "object",
                "地址 itemAddrDTO{area,city,divisionId,gps,poiId,poiName,prov}",
            ),
            _param(
                "item_post_fee",
                "object",
                "运费 itemPostFeeDTO{canFreeShipping,supportFreight,onlyTakeSelf,templateId,postPriceInCent}",
            ),
            _param("delivery", "object", "配送设置{choice,post_price,can_self_pickup}"),
            _param("item_label_ext_list", "array", "扩展标签 itemLabelExtList[]"),
            _param(
                "user_rights_protocols", "array", "用户权益协议[]{enable,serviceCode}"
            ),
            _param("default_price", "number", "默认价格 defaultPrice"),
        ],
        returns="ItemPublishResult{ item_id,status,publish_scene }",
        require_confirm=True,
    ),
    _tool(
        "update_item",
        _QUERY_ACTION,
        "更新闲鱼商品信息（标题/简介/价格/库存/上下架）。",
        parameters=[
            _param("item_id", description="商品 ID", required=True),
            _param("title", description="新标题"),
            _param("description", description="新简介"),
            _param("price_in_cent", "number", "新价格（分）"),
            _param("quantity", "number", "新库存"),
            _param(
                "status",
                description="商品状态",
                enum=["on_sale", "off_shelf", "sold_out"],
            ),
        ],
        returns="ItemUpdateResult{ item_id,status,updated_at }",
        require_confirm=True,
    ),
    _tool(
        "update_item_price",
        _QUERY_ACTION,
        "调整闲鱼商品价格（仅改价，不修改其它字段）。",
        parameters=[
            _param("item_id", description="商品 ID", required=True),
            _param("price_in_cent", "number", "新价格（分）", required=True),
            _param("orig_price_in_cent", "number", "新原价（分）"),
        ],
        returns="Price{ current_price,original_price,currency }",
        require_confirm=True,
    ),
    _tool(
        "get_category_recommend",
        _QUERY_ONLY,
        "根据商品标题获取推荐分类与属性（categoryPredictResult）。",
        parameters=[
            _param("title", description="商品标题", required=True),
            _param("description", description="商品简介"),
        ],
        returns="CategoryRecommend{ cat_id,cat_name,channel_cat_id,tb_cat_id,card_list[],category_predict_result }",
    ),
    _tool(
        "get_default_address",
        _QUERY_ONLY,
        "查询默认发货地址（commonAddresses）。",
        parameters=[
            _param("gps", description="定位坐标（可选）"),
            _param("division_id", description="行政区划 ID（可选）"),
        ],
        returns="DefaultAddress{ poi_id,poi_name,area,city,prov,division_id,gps }",
    ),
    _tool(
        "upload_media",
        _QUERY_ACTION,
        "上传图片/媒体到闲鱼 CDN，返回可用的图片 URL 与 pix。",
        parameters=[
            _param("file_path", description="本地文件路径"),
            _param("url", description="远程 URL（与 file_path 二选一）"),
            _param("content_type", description="MIME 类型，默认 image/jpeg"),
        ],
        returns="MediaUpload{ url,pix,width,height,size }",
        require_confirm=True,
    ),
    _tool(
        "refresh_token",
        _QUERY_ACTION,
        "刷新闲鱼登录态（loginuser.get），返回新的 cookies / token。",
        parameters=[_param("cookies", description="当前 cookies 字符串")],
        returns="TokenResult{ cookies,user_id,display_name,refreshed_at }",
        require_confirm=True,
    ),
    _tool(
        "get_token",
        _QUERY_ONLY,
        "使用登录态换取闲鱼 IM token（login.token）。",
        parameters=[
            _param("cookies", description="当前 cookies 字符串", required=True)
        ],
        returns="TokenResult{ cookies,user_id,display_name,access_token }",
    ),
    _tool(
        "login_qrcode",
        _QUERY_ACTION,
        "获取闲鱼扫码登录二维码，并轮询登录状态。",
        parameters=[
            _param(
                "action", description="操作类型", default="get", enum=["get", "poll"]
            ),
            _param("session_id", description="轮询时的会话 ID"),
        ],
        returns="QRCodeLogin{ qr_url,session_id,status,cookies }",
        require_confirm=True,
    ),
    # ── XianYuApis-compatible lwp tools (3) ────────────────────────────────
    _tool(
        "get_conversation_history",
        _QUERY_ONLY,
        "拉取会话历史消息（listUserMessages，支持游标分页）。",
        parameters=[
            _param("cid", description="会话 ID（cid）", required=True),
            _param("next_cursor", description="分页游标 nextCursor"),
            _param("count", "number", "拉取条数", default=20),
        ],
        returns="ConversationHistory{ has_more,next_cursor,messages[] }",
    ),
    _tool(
        "create_conversation",
        _QUERY_ACTION,
        "创建/打开与指定用户的单聊会话（SingleChatConversation.create）。",
        parameters=[
            _param(
                "pair_first", description="发起方用户 ID（pairFirst）", required=True
            ),
            _param(
                "pair_second", description="接收方用户 ID（pairSecond）", required=True
            ),
            _param("biz_type", description="业务类型 bizType"),
            _param("item_id", description="关联商品 ID（extension.itemId）"),
            _param("ctx", description="上下文 ctx"),
        ],
        returns="ConversationCreate{ cid,conversation_type,created_at }",
        require_confirm=True,
    ),
    _tool(
        "send_message",
        _QUERY_ACTION,
        "发送闲鱼消息（sendByReceiverScope，支持文本/图片/音频/交易卡片）。",
        parameters=[
            _param("cid", description="会话 ID（cid）", required=True),
            _param("conversation_type", "number", "会话类型", default=1),
            _param(
                "content_type",
                "number",
                "内容类型 contentType",
                default=1,
                enum=["1", "2", "3", "26"],
            ),
            _param("text", description="文本内容（contentType=1 时）"),
            _param("image_url", description="图片 URL（contentType=2 时）"),
            _param("audio_url", description="音频 URL（contentType=3 时）"),
            _param("duration_ms", "number", "音频时长（毫秒）"),
            _param("custom", "object", "自定义内容 custom{type,data}"),
            _param("uuid", description="消息幂等 UUID"),
            _param("red_point_policy", "number", "红点策略", default=0),
            _param("ext_json", description="扩展 JSON（extJson）"),
            _param("mtags", description="消息标签 mtags"),
            _param("msg_read_status_setting", "number", "已读状态设置", default=1),
            _param("actual_receivers", "array", "实际接收人 actualReceivers[]"),
        ],
        returns="SendMessageResult{ uuid,msg_id,sent_at }",
        require_confirm=True,
    ),
    # ── TaoBaoApis-compatible tools (6, taobao_ prefix) ────────────────────
    _tool(
        "taobao_get_token",
        _QUERY_ONLY,
        "使用淘宝登录态换取 IM token（mtop.taobao.login.token.get.h5）。",
        semantic_id="get_token",
        parameters=[
            _param("cookies", description="当前 cookies 字符串", required=True)
        ],
        returns="TokenResult{ cookies, user_id, access_token }",
        platform="taobao",
    ),
    _tool(
        "taobao_get_goods_info",
        _QUERY_ONLY,
        "解析淘宝商品页面，提取卖家 userId 与 data-encryptuid（用于建会话）。",
        semantic_id="get_goods_info",
        parameters=[
            _param("goods_url", description="淘宝/天猫商品详情页 URL", required=True)
        ],
        returns="GoodsInfo{ uid, encrypt_uid }",
        platform="taobao",
    ),
    _tool(
        "taobao_upload_media",
        _QUERY_ACTION,
        "上传图片到淘宝 CDN（stream-upload.taobao.com），返回 fileId / url / pix。",
        semantic_id="upload_media",
        parameters=[_param("file_path", description="本地图片文件路径", required=True)],
        returns="MediaUpload{ object{url,fileId,pix,size,width,height} }",
        platform="taobao",
        require_confirm=True,
    ),
    _tool(
        "taobao_get_conversation_history",
        _QUERY_ONLY,
        "拉取淘宝会话历史消息（/r/MessageManager/listUserMessages，支持游标分页）。",
        semantic_id="get_conversation_history",
        parameters=[
            _param("cid", description="会话 ID（cid）", required=True),
            _param("next_cursor", description="分页游标 nextCursor"),
            _param("count", "number", "拉取条数", default=20),
        ],
        returns="ConversationHistory{ has_more, next_cursor, messages[] }",
        platform="taobao",
    ),
    _tool(
        "taobao_create_conversation",
        _QUERY_ACTION,
        "创建/打开与指定淘宝用户的单聊会话（/r/SingleChatConversation/create，需要 encryptUid）。",
        semantic_id="create_conversation",
        parameters=[
            _param("encrypt_uid", description="接收方 encryptUid", required=True),
        ],
        returns="ConversationCreate{ cid, conversation_type, created_at }",
        platform="taobao",
        require_confirm=True,
    ),
    _tool(
        "taobao_send_message",
        _QUERY_ACTION,
        "发送淘宝消息（/r/MessageSend/sendByReceiverScope，支持文本/图片）。",
        semantic_id="send_message",
        parameters=[
            _param("cid", description="会话 ID（cid）", required=True),
            _param("toid", description="接收方用户 ID", required=True),
            _param("sender_nick", description="发送方昵称（如 cntaobao{_nk_}）"),
            _param(
                "content_type",
                "number",
                "内容类型 contentType",
                default=1,
                enum=["1", "101"],
            ),
            _param("text", description="文本内容（contentType=1 时）"),
            _param("image_url", description="图片 URL（contentType=101 时）"),
            _param("file_id", description="上传媒体后得到的 fileId"),
            _param("width", "number", "图片宽度"),
            _param("height", "number", "图片高度"),
        ],
        returns="SendMessageResult{ uuid, msg_id, sent_at }",
        platform="taobao",
        require_confirm=True,
    ),
]

#: Names of every declared tool, in catalog order.
TOOL_NAMES: Final[tuple[str, ...]] = tuple(
    tool["name"] for tool in ESPL_TOOL_DEFINITIONS
)

#: Tools that change state and therefore need ``confirm=true``.
CONFIRM_REQUIRED_TOOLS: Final[frozenset[str]] = frozenset(
    tool["name"] for tool in ESPL_TOOL_DEFINITIONS if tool.get("require_confirm")
)


class ToolError(RuntimeError):
    """Base class for tool-bridge failures."""

    def __init__(self, message: str, *, call_id: str = "", tool: str = "") -> None:
        super().__init__(message)
        self.call_id = call_id
        self.tool = tool


class ToolCallTimeout(ToolError):
    """Raised when a ``tool_result`` did not arrive before the deadline."""


class ToolCallAborted(ToolError):
    """Raised when the connection closed with the call still pending."""


class ToolCallFailed(ToolError):
    """Raised when the gateway answered ``success=false`` (opt-in)."""

    def __init__(
        self,
        message: str,
        *,
        call_id: str = "",
        tool: str = "",
        result: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, call_id=call_id, tool=tool)
        self.result = result or {}


class PendingToolCalls:
    """Registry of in-flight tool calls for a single connection.

    Safe for concurrent use: every mutation happens on the event loop thread.
    """

    __slots__ = ("_pending",)

    def __init__(self) -> None:
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}

    def __len__(self) -> int:
        return len(self._pending)

    def __contains__(self, call_id: object) -> bool:
        return call_id in self._pending

    @property
    def call_ids(self) -> tuple[str, ...]:
        """Snapshot of the currently pending call identifiers."""

        return tuple(self._pending)

    def create(self, call_id: str) -> asyncio.Future[dict[str, Any]]:
        """Create and register a future for ``call_id``.

        Raises:
            ToolError: If ``call_id`` is already pending.
        """

        if call_id in self._pending:
            raise ToolError(f"duplicate call_id: {call_id}", call_id=call_id)
        future: asyncio.Future[dict[str, Any]] = (
            asyncio.get_running_loop().create_future()
        )
        self._pending[call_id] = future
        return future

    def resolve(self, call_id: str, result: Mapping[str, Any] | None) -> bool:
        """Settle the pending call ``call_id`` with ``result``.

        Returns:
            ``True`` when a pending call was found and completed, ``False`` for
            an unknown or already-settled ``call_id``.
        """

        future = self._pending.pop(call_id, None)
        if future is None:
            return False
        if not future.done():
            future.set_result(dict(result or {}))
        return True

    def discard(self, call_id: str) -> bool:
        """Forget a pending call without settling it."""

        return self._pending.pop(call_id, None) is not None

    def fail_all(self, reason: str) -> int:
        """Fail every pending call with :class:`ToolCallAborted`.

        Returns:
            The number of calls that were failed.
        """

        pending, self._pending = self._pending, {}
        for call_id, future in pending.items():
            if future.done():
                continue
            future.set_exception(ToolCallAborted(reason, call_id=call_id))
        return len(pending)


class ToolBridge:
    """Binds a connection to the tool protocol (catalog + calls)."""

    def __init__(
        self, connection: Any, logger: Any = None, *, default_timeout: float = 15.0
    ) -> None:
        self.connection = connection
        self.logger = logger
        self.default_timeout = default_timeout
        self.pending = PendingToolCalls()
        self.gateway_tools: list[dict[str, Any]] = []
        self.catalog_sent = False

    # ── catalog ────────────────────────────────────────────────────────────

    def catalog_frame(self) -> dict[str, Any]:
        """Build the outbound ``tool_catalog`` frame with all 25 tools."""

        return protocol.build_tool_catalog_frame(
            ESPL_TOOL_DEFINITIONS,
            adapter_id=getattr(self.connection, "adapter_id", ""),
            instance_id=getattr(self.connection, "instance_id", ""),
        )

    async def send_catalog(self) -> None:
        """Publish this adapter's tool catalog (call right after ``connected``)."""

        await self.connection.send_frame(self.catalog_frame())
        self.catalog_sent = True

    def remember_gateway_catalog(self, frame: Mapping[str, Any]) -> int:
        """Cache tools pushed down by the gateway.

        Both the top-level ``tools`` and ``payload.tools`` spellings are
        accepted (``tool_router.go`` accepts both). Returns how many tools were
        cached.
        """

        source: Mapping[str, Any] = frame
        payload = frame.get("payload")
        if isinstance(payload, Mapping) and "tools" in payload:
            source = payload

        raw_tools = source.get("tools")
        if not isinstance(raw_tools, list):
            return 0

        merged = {
            tool.get("name"): tool
            for tool in self.gateway_tools
            if isinstance(tool, dict)
        }
        for raw in raw_tools:
            if (
                isinstance(raw, Mapping)
                and isinstance(raw.get("name"), str)
                and raw["name"]
            ):
                merged[raw["name"]] = dict(raw)
        self.gateway_tools = list(merged.values())
        return len(raw_tools)

    def get_gateway_tool(self, name: str) -> dict[str, Any] | None:
        """Return a cached gateway tool definition by name."""

        for tool in self.gateway_tools:
            if tool.get("name") == name:
                return tool
        return None

    def list_gateway_tools(self, category: str = "") -> list[dict[str, Any]]:
        """List cached gateway tools, optionally filtered by category."""

        if not category:
            return list(self.gateway_tools)
        return [tool for tool in self.gateway_tools if tool.get("category") == category]

    # ── calls ──────────────────────────────────────────────────────────────

    def resolve_tool_result(
        self, call_id: str, result: Mapping[str, Any] | None
    ) -> bool:
        """Settle the pending call — called by the connection on ``tool_result``."""

        return self.pending.resolve(call_id, result)

    def fail_pending(self, reason: str = "connection closed") -> int:
        """Fail every pending call (called when the connection dies)."""

        return self.pending.fail_all(reason)

    async def call_tool(
        self,
        tool: str,
        arguments: Mapping[str, Any] | None = None,
        conversation_id: str = "",
        instance_id: str = "",
        timeout: float | None = None,
        *,
        confirm: bool | None = None,
        semantic_id: str = "",
        raise_on_failure: bool = False,
    ) -> dict[str, Any]:
        """Invoke a gateway tool and await its ``tool_result`` payload.

        Args:
            tool: Tool name from :data:`ESPL_TOOL_DEFINITIONS`.
            arguments: Tool arguments.
            conversation_id: Conversation context, passed through to the bridge.
            instance_id: Target instance; defaults to the connection's.
            timeout: Deadline in seconds; defaults to ``default_timeout`` (15s).
                The pending entry is always cleaned up on timeout.
            confirm: Confirmation flag; defaults to ``True`` for tools that
                declare ``require_confirm`` and ``False`` otherwise.
            semantic_id: Overrides the semantic id sent with the call.
            raise_on_failure: Raise :class:`ToolCallFailed` when the bridge
                reports ``success=false`` instead of returning the payload.

        Returns:
            The ``tool_result`` payload dictionary.

        Raises:
            ToolError: If ``tool`` or the instance is unknown.
            ToolCallTimeout: If no result arrived in time.
            ToolCallAborted: If the connection closed while waiting.
            ToolCallFailed: If ``raise_on_failure`` and the call failed.
        """

        if not tool:
            raise ToolError("tool must not be empty", tool=tool)
        target_instance = instance_id or getattr(self.connection, "instance_id", "")
        if not target_instance:
            raise ToolError("instance_id is required for tool calls", tool=tool)
        if confirm is None:
            confirm = tool in CONFIRM_REQUIRED_TOOLS

        deadline = self.default_timeout if timeout is None else float(timeout)
        call_id = protocol.generate_event_id()

        frame = protocol.build_tool_call_frame(
            tool=tool,
            instance_id=target_instance,
            arguments=arguments,
            call_id=call_id,
            semantic_id=semantic_id,
            conversation_id=conversation_id,
            confirm=bool(confirm),
            timeout_ms=int(deadline * 1000),
            adapter_id=getattr(self.connection, "adapter_id", ""),
        )

        future = self.pending.create(call_id)
        try:
            await self.connection.send_frame(frame)
            result = await asyncio.wait_for(future, deadline)
        except asyncio.TimeoutError:
            self.pending.discard(call_id)
            raise ToolCallTimeout(
                f"tool call {tool!r} timed out after {deadline:g}s",
                call_id=call_id,
                tool=tool,
            ) from None
        except asyncio.CancelledError:
            self.pending.discard(call_id)
            raise

        if raise_on_failure and not result.get("success", False):
            raise ToolCallFailed(
                str(result.get("error") or f"tool call {tool!r} failed"),
                call_id=call_id,
                tool=tool,
                result=result,
            )
        return result


_DEFAULT_CONNECTION: Any = None


def set_default_connection(connection: Any) -> None:
    """Register the connection used by :func:`call_tool` when none is passed."""

    global _DEFAULT_CONNECTION
    _DEFAULT_CONNECTION = connection


def get_default_connection() -> Any:
    """Return the connection registered by :func:`set_default_connection`."""

    return _DEFAULT_CONNECTION


def clear_default_connection(connection: Any = None) -> None:
    """Forget the default connection.

    When ``connection`` is given the default is only cleared if it is the
    currently registered one, so a stale close cannot drop a newer link.
    """

    global _DEFAULT_CONNECTION
    if connection is None or _DEFAULT_CONNECTION is connection:
        _DEFAULT_CONNECTION = None


def _bridge_for(connection: Any) -> ToolBridge:
    """Return (creating if needed) the tool bridge bound to ``connection``."""

    bridge = getattr(connection, "tool_bridge", None)
    if isinstance(bridge, ToolBridge):
        return bridge
    bridge = ToolBridge(connection, getattr(connection, "logger", None))
    connection.tool_bridge = bridge
    return bridge


async def call_tool(
    connection_or_tool: Any,
    tool: str | Mapping[str, Any] | None = None,
    arguments: Mapping[str, Any] | None = None,
    conversation_id: str = "",
    instance_id: str = "",
    timeout: float | None = None,
    *,
    confirm: bool | None = None,
    semantic_id: str = "",
    raise_on_failure: bool = False,
) -> dict[str, Any]:
    """Invoke a gateway tool and return the ``tool_result`` payload.

    Both call styles are accepted:

    ``call_tool(tool, arguments, conversation_id, instance_id, timeout)``
        uses the connection registered via :func:`set_default_connection`
        (the transport does this for every live link).
    ``call_tool(connection, tool, arguments, ...)``
        targets an explicit connection.
    """

    if isinstance(connection_or_tool, str):
        connection = get_default_connection()
        tool_name = connection_or_tool
    else:
        connection = connection_or_tool
        tool_name = tool if isinstance(tool, str) else ""

    if connection is None:
        raise ToolError("no live ESPL connection", tool=tool_name or "")
    if not tool_name:
        raise ToolError("tool must not be empty", tool="")

    return await _bridge_for(connection).call_tool(
        tool_name,
        arguments,
        conversation_id=conversation_id,
        instance_id=instance_id,
        timeout=timeout,
        confirm=confirm,
        semantic_id=semantic_id,
        raise_on_failure=raise_on_failure,
    )


__all__ = [
    "CONFIRM_REQUIRED_TOOLS",
    "ESPL_TOOL_DEFINITIONS",
    "PendingToolCalls",
    "TOOL_NAMES",
    "ToolBridge",
    "ToolCallAborted",
    "ToolCallFailed",
    "ToolCallTimeout",
    "ToolError",
    "call_tool",
    "clear_default_connection",
    "get_default_connection",
    "set_default_connection",
]
