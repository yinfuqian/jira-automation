"""session 模块负责把会话状态放进 Redis，供网关与 Celery worker 共享。

网关与 worker 是不同进程，会话（当前选中的项目）、消息去重标记、
流式消息上下文都必须落在 Redis，不能放在进程内存。
"""
from __future__ import annotations

import json
import time


# 会话键：一个用户在一个会话（群或单聊）里选中的项目。
SESSION_KEY = "chatbot:session:{chatid}:{userid}"
# 消息去重键：企业微信在超时或网络抖动时会重推，同一 msgid 只能处理一次。
MSGID_KEY = "chatbot:msgid:{msgid}"
# 流式消息上下文：worker 结束后需要据此回推最终内容。
STREAM_KEY = "chatbot:stream:{task_id}"
# 网关存活标记：健康检查据此判断长连接进程是否还在。
ALIVE_KEY = "chatbot:gateway:alive"
# 最近互动标记：独立于会话键保存更久，用于判断“会话已过期”。
ACTIVITY_TTL_SECONDS = 30 * 86400


def _text(value):
    """把标识类参数归一化为去空白的字符串。"""
    return str(value or "").strip()


class ChatSessionStore:
    """基于 Redis 的会话存储；所有键都带 TTL，避免无限增长。

    `namespace` 用于隔离多个机器人。默认值 `chatbot` 保持原有键名不变，
    知识机器人传入 `chatbot:knowledge` 后不会读写原机器人的任何键。
    """

    def __init__(
        self,
        client,
        ttl_seconds=14400,
        dedupe_ttl_seconds=86400,
        namespace="chatbot",
        ttl_resolver=None,
    ):
        """注入 Redis 客户端、关键 TTL 与键命名空间。

        `ttl_resolver(userid) -> int` 用于按用户覆盖会话有效期；返回 0 或
        异常时回落到 `ttl_seconds`。
        """
        self._client = client
        self._ttl = max(60, int(ttl_seconds or 14400))
        self._dedupe_ttl = max(60, int(dedupe_ttl_seconds or 86400))
        self._ttl_resolver = ttl_resolver
        text = str(namespace or "chatbot").strip().strip(":") or "chatbot"
        self._namespace = text

    def ttl_for(self, userid):
        """返回该用户的会话有效期；未单独配置时用默认值。"""
        if self._ttl_resolver is not None:
            try:
                value = int(self._ttl_resolver(_text(userid)) or 0)
            except (TypeError, ValueError):
                value = 0
            except Exception:  # noqa: BLE001 - 解析失败必须回落到默认值
                value = 0
            if value >= 60:
                return value
        return self._ttl

    def _key(self, suffix):
        """拼接带命名空间的 Redis 键。"""
        return f"{self._namespace}:{str(suffix).lstrip(':')}"

    def _session_key(self, chatid, userid):
        """拼出会话键；单聊没有 chatid 时用 userid 兜底。"""
        return self._key(
            "session:{}:{}".format(_text(chatid) or _text(userid), _text(userid))
        )

    def _load_session(self, chatid, userid):
        """读取整个会话对象；缺失或内容损坏时返回空字典。"""
        raw = self._client.get(self._session_key(chatid, userid))
        if not raw:
            return {}
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        return payload if isinstance(payload, dict) else {}

    def _save_session(self, chatid, userid, payload):
        """写回会话对象并刷新 TTL。"""
        self._client.set(
            self._session_key(chatid, userid),
            json.dumps(payload, ensure_ascii=False),
            ex=self.ttl_for(userid),
        )

    def get_project_key(self, chatid, userid):
        """读取当前会话选中的项目标识，未选择时返回空串。"""
        return _text(self._load_session(chatid, userid).get("project_key"))

    def set_project(self, chatid, userid, project_key):
        """记录当前会话选中的项目，并保留尚未消费的待回答问题。"""
        payload = self._load_session(chatid, userid)
        payload["project_key"] = _text(project_key)
        payload["updated_at"] = time.time()
        self._save_session(chatid, userid, payload)

    def clear_project(self, chatid, userid):
        """清除项目选择，但保留待回答问题，返回该问题供菜单提示。"""
        payload = self._load_session(chatid, userid)
        payload.pop("project_key", None)
        question = _text(payload.get("pending_question"))
        if question:
            payload["updated_at"] = time.time()
            self._save_session(chatid, userid, payload)
        else:
            self._client.delete(self._session_key(chatid, userid))
        return question

    def set_pending_question(self, chatid, userid, question):
        """暂存用户尚未选择项目时提出的问题，选完项目后直接回答。"""
        payload = self._load_session(chatid, userid)
        payload["pending_question"] = _text(question)
        payload["updated_at"] = time.time()
        self._save_session(chatid, userid, payload)

    def pop_pending_question(self, chatid, userid):
        """取出并清除待回答问题；没有时返回空串。"""
        payload = self._load_session(chatid, userid)
        question = _text(payload.pop("pending_question", ""))
        if question:
            payload["updated_at"] = time.time()
            self._save_session(chatid, userid, payload)
        return question

    def claim_msgid(self, msgid):
        """抢占消息处理权；返回 True 表示首次处理，False 表示重复推送。"""
        key = self._key(f"msgid:{_text(msgid)}")
        if not _text(msgid):
            return True
        return bool(self._client.set(key, "1", nx=True, ex=self._dedupe_ttl))

    def save_stream(self, task_id, payload):
        """保存一条流式消息的上下文，供 worker 结束后回推。"""
        self._client.set(
            self._key(f"stream:{_text(task_id)}"),
            json.dumps(payload, ensure_ascii=False),
            ex=self._ttl,
        )

    def load_stream(self, task_id):
        """读取流式消息上下文，缺失时返回空字典。"""
        raw = self._client.get(self._key(f"stream:{_text(task_id)}"))
        if not raw:
            return {}
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        return payload if isinstance(payload, dict) else {}

    def drop_stream(self, task_id):
        """删除流式消息上下文。"""
        self._client.delete(self._key(f"stream:{_text(task_id)}"))

    def mark_alive(self, ttl_seconds=90):
        """写入网关心跳；健康检查读取该键判断长连接进程是否存活。"""
        self._client.set(self._key("gateway:alive"), str(time.time()), ex=max(10, int(ttl_seconds)))

    def alive_at(self):
        """返回网关最近一次心跳时间戳，未上报时返回 0。"""
        raw = self._client.get(self._key("gateway:alive"))
        try:
            return float(raw or 0)
        except (TypeError, ValueError):
            return 0.0

    def get_dialog(self, chatid, userid):
        """读取当前会话的多轮故障追问状态，未开始时返回空字典。"""
        dialog = self._load_session(chatid, userid).get("dialog")
        return dict(dialog) if isinstance(dialog, dict) else {}

    def set_dialog(self, chatid, userid, dialog):
        """保存多轮故障追问状态，并刷新会话 TTL。"""
        payload = self._load_session(chatid, userid)
        payload["dialog"] = dict(dialog or {})
        payload["updated_at"] = time.time()
        self._save_session(chatid, userid, payload)

    def clear_dialog(self, chatid, userid):
        """清除多轮故障追问状态，但保留项目选择等其它会话字段。"""
        payload = self._load_session(chatid, userid)
        payload.pop("dialog", None)
        if payload:
            payload["updated_at"] = time.time()
            self._save_session(chatid, userid, payload)
        else:
            self._client.delete(self._session_key(chatid, userid))

    def get_context(self, chatid, userid, name):
        """读取会话内的附加上下文（如上一轮故障分析结果）。"""
        value = self._load_session(chatid, userid).get(str(name or ""))
        return dict(value) if isinstance(value, dict) else {}

    def set_context(self, chatid, userid, name, value):
        """保存会话内的附加上下文；传空值表示删除。"""
        key = str(name or "").strip()
        if not key:
            return
        payload = self._load_session(chatid, userid)
        if value:
            payload[key] = dict(value) if isinstance(value, dict) else value
        else:
            payload.pop(key, None)
        payload["updated_at"] = time.time()
        self._save_session(chatid, userid, payload)

    def reset(self, chatid, userid):
        """删除整个会话，包含项目选择、待回答问题与故障追问状态。"""
        self._client.delete(self._session_key(chatid, userid))

    def touch_session(self, chatid, userid):
        """刷新已存在会话的过期时间；会话不存在时不重建。

        用户每发一条消息都会续期，避免“正在连续追问却中途过期”。
        """
        key = self._session_key(chatid, userid)
        exists = getattr(self._client, "exists", None)
        expire = getattr(self._client, "expire", None)
        if not callable(exists) or not callable(expire):
            return False
        try:
            if not exists(key):
                return False
            expire(key, self.ttl_for(userid))
            return True
        except Exception:  # noqa: BLE001 - 续期失败不能影响正常问答
            return False

    def touch_activity(self, chatid, userid, has_context=None):
        """记录最近一次互动；独立于会话键，会话过期后仍能判断上次时间。

        标记里同时记录上一次是否带有分析上下文，避免对纯闲聊也提示“会话过期”。
        """
        key = self._key(
            "activity:{}:{}".format(
                _text(chatid) or _text(userid), _text(userid)
            )
        )
        raw = self._client.get(key)
        payload = {}
        if raw:
            try:
                value = json.loads(raw)
                payload = value if isinstance(value, dict) else {}
            except (TypeError, ValueError):
                payload = {}
        payload["at"] = time.time()
        if has_context is not None:
            payload["has_context"] = bool(has_context)
        self._client.set(
            key,
            json.dumps(payload, ensure_ascii=False),
            ex=max(60, int(ACTIVITY_TTL_SECONDS)),
        )

    def last_activity(self, chatid, userid):
        """返回最近互动时间与是否带有分析上下文。"""
        key = self._key(
            "activity:{}:{}".format(
                _text(chatid) or _text(userid), _text(userid)
            )
        )
        raw = self._client.get(key)
        if not raw:
            return 0.0, False
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            return 0.0, False
        if not isinstance(payload, dict):
            return 0.0, False
        try:
            return float(payload.get("at") or 0), bool(payload.get("has_context"))
        except (TypeError, ValueError):
            return 0.0, False
