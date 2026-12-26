# SPDX-License-Identifier: GPL-3.0-only
"""OneBot transport -> durable Soyo channel -> real native DSH host.

The model/agent loop lives in DSH, not in this process. No Hermes import,
ambient judgment, catch-up, token streaming, or implicit send retry.
"""
from __future__ import annotations

import argparse
import asyncio
import functools
from concurrent.futures import ThreadPoolExecutor
import inspect
import json
import logging
import os
import signal
import stat
import subprocess
import time
import hashlib
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx
import websockets
from soyo.platform import assert_private, is_root, uid
from soyo.transport import private_client

from . import CatchupPolicy, CatchupRunner, ChannelConfig, ChannelRoute, HistoryPage, PortResult, SoyoQQChannel
from .contracts import InboundEnvelope, qq_id
from .inbound import parse_message
from .journal import SoyoQQJournal
from .native_memory import call as memory_call, record
from .native_tools import call as native_tool_call, read_media
from .media_cache import precache as precache_media
from .outbound import classify_send_response


log = logging.getLogger("soyo.qq.native")


# This is a host-owned compatibility shortcut, not a model capability.  Keep
# both the trigger and response exact so an action-brain edit cannot turn it
# into arbitrary group publication.
FIXED_SL_TRIGGER = "#sl"
FIXED_SL_REPLY = "SnowLuma 状态\n版本: 6.789.13\n平台: 沉思者阵列\n运行时长: 40个千年"
# Owner disabled the fixed #sl easter egg on 2026-11-19.  Keep the exact
# recognizer so the event is consumed without waking DSH, but never publish
# the fixed reply.  Flip this flag to restore the shortcut.
FIXED_SL_REPLY_ENABLED = False


def private_config(path):
    path = Path(path)
    assert_private(path, max_bytes=2 * 1024 * 1024)
    config = json.loads(path.read_text(encoding="utf-8"))
    if not qq_id(config["account_id"]):
        raise ValueError("account missing")
    for field, scheme in [("http_url", "http"), ("ws_url", "ws")]:
        url = urlsplit(config[field])
        if (url.scheme != scheme or url.hostname != "127.0.0.1" or not url.port
                or url.username or url.password or url.query or url.fragment):
            raise ValueError("OneBot endpoints must be explicit clean loopback URLs")
    for field in ("media_root", "tool_script", "media_script", "publication_root"):
        if field in config and config[field] and not Path(config[field]).is_absolute():
            raise ValueError("explicit absolute deployment paths required")
    return config


class NapCat:
    def __init__(self, config):
        self.config = config
        self.client = httpx.Client(base_url=config["http_url"], trust_env=False,
            timeout=15, headers={"Authorization": "Bearer " + config["onebot_token"]})

    def action(self, action, params=None):
        response = self.client.post("/" + action, json=params or {})
        response.raise_for_status()
        if len(response.content) > 8 * 1024 * 1024:
            raise ValueError("OneBot response too large")
        return response.json()

    def read(self, action, params=None):
        if action not in {"get_login_info", "get_group_list", "get_group_member_list", "get_friend_list", "get_group_msg_history"}:
            raise ValueError("unsupported read action")
        body = self.action(action, params)
        if body.get("retcode") != 0:
            raise ValueError("OneBot read rejected")
        return body["data"]

    def send(self, plan):
        if plan.action not in {"send_group_msg", "send_private_msg"}:
            raise ValueError("unsupported send")
        # Exactly one attempt; the caller has already fsynced its fence.
        return self.action(plan.action, dict(plan.params))

    def send_fixed_sl_reply(self, group_id: str):
        """Send the one deployment-owned ``#sl`` response.

        This narrow method is deliberately separate from ``native_tools``:
        model-authored actions still cannot send ordinary group text.  The
        caller has already admitted the exact inbound event and route.
        """

        target = qq_id(group_id)
        if not target:
            raise ValueError("fixed reply group id required")
        return self.action("send_group_msg", {
            "group_id": int(target),
            "message": [{"type": "text", "data": {"text": FIXED_SL_REPLY}}],
        })

    def routes(self):
        if qq_id(self.read("get_login_info").get("user_id")) != self.config["account_id"]:
            raise ValueError("NapCat login identity mismatch")
        routes = []
        self.names = {}
        allow = set(self.config.get("allowed_users", []))
        block = set(self.config.get("blocked_users", []))
        for group in self.read("get_group_list"):
            gid = qq_id(group.get("group_id"))
            if not gid:
                continue
            try:
                members = {qq_id(row.get("user_id")) for row in self.read("get_group_member_list", {"group_id": int(gid)})}
            except Exception:
                log.warning("Group membership unavailable; route not admitted")
                continue
            members.discard("")
            members -= block
            if allow:
                members &= allow
            routes.append(ChannelRoute("qq-group-" + gid, "group", gid, self.config["account_id"], frozenset(members)))
            self.names["qq-group-" + gid] = str(group.get("group_name") or gid)[:80]
        friend_rows = self.read("get_friend_list")
        friends = {qq_id(item.get("user_id")) for item in friend_rows}
        friend_names = {qq_id(item.get("user_id")): str(item.get("remark") or item.get("nickname") or item.get("user_id"))[:80] for item in friend_rows}
        friends.update(self.config.get("memory_private_peers", []))
        for peer in friends - block - {"", self.config["account_id"]}:
            if not allow or peer in allow:
                routes.append(ChannelRoute("qq-private-" + peer, "private", peer, self.config["account_id"]))
                self.names["qq-private-" + peer] = friend_names.get(peer, peer)
        return routes


class NapCatHistory:
    """Bounded reconnect history adapter; historical rows never wake a turn."""

    def __init__(self, napcat):
        self.napcat = napcat

    def get_history_page(self, route, *, since, cursor, limit):
        if route.message_type != "group":
            return HistoryPage(events=(), next_cursor=None, complete=True)
        params = {"group_id": int(route.target_id), "count": min(100, int(limit))}
        if cursor:
            try:
                params["message_seq"] = int(cursor)
            except (TypeError, ValueError):
                return HistoryPage(events=(), next_cursor=None, complete=False)
        try:
            data = self.napcat.read("get_group_msg_history", params)
        except Exception:
            return HistoryPage(events=(), next_cursor=None, complete=False)
        messages = data.get("messages", data) if isinstance(data, dict) else data
        if not isinstance(messages, list):
            return HistoryPage(events=(), next_cursor=None, complete=False)
        # OneBot history implementations differ in cursor fields.  The
        # runner treats a missing cursor as a complete bounded page.
        next_cursor = None
        if len(messages) >= params["count"] and messages:
            last = messages[0] if isinstance(messages[0], dict) else {}
            value = last.get("message_id") or last.get("message_seq")
            next_cursor = str(value) if value else None
        return HistoryPage(events=messages, next_cursor=next_cursor, complete=next_cursor is None)


def _forward_segment_text(segment: dict) -> str:
    if not isinstance(segment, dict):
        return ""
    kind = str(segment.get("type") or "")
    data = segment.get("data") if isinstance(segment.get("data"), dict) else {}
    if kind == "text":
        return str(data.get("text") or "")
    if kind == "at":
        return "@" + str(data.get("qq") or data.get("user_id") or "")
    if kind:
        return "[" + kind + "]"
    return ""


def resolve_forward_context(config, envelope: dict) -> dict:
    from .forward_context import resolve
    return resolve(config, envelope, native_tool_call)


def resolve_reply_context(config, envelope: dict) -> dict:
    reply_id = str(envelope.get("reply_to") or "")
    if not reply_id:
        return {"state": "not_requested"}
    try:
        result = native_tool_call(config, {"action": "get_msg", "params": {"message_id": reply_id},
            "reply_lookup": True, "route_id": envelope["route_id"], "sender_id": envelope["sender_id"],
            "scene_target_id": envelope["target_id"], "scene_event_id": envelope["event_id"],
            "message_type": envelope.get("message_type")})
        if not result.get("success"):
            return {"state": "unavailable", "message_id": reply_id, "reason": str(result.get("error") or "read_rejected")[:160]}
        data = result.get("data") if isinstance(result.get("data"), dict) else {}
        parsed = parse_message(data.get("message") or data.get("raw_message") or "")
        text = parsed.text_with_media.strip()[:8000]
        if not text:
            return {"state": "unavailable", "message_id": reply_id, "reason": "quoted_message_has_no_text"}
        sender = data.get("sender") if isinstance(data.get("sender"), dict) else {}
        return {"state": "resolved", "kind": "platform", "message_id": reply_id,
            "sender_id": str(sender.get("user_id") or data.get("user_id") or ""),
            "sender_name": str(sender.get("card") or sender.get("nickname") or "")[:120],
            "text": text, "media": [item.as_dict() for item in parsed.media[:8]]}
    except Exception as error:
        return {"state": "unavailable", "message_id": reply_id, "reason": type(error).__name__}


def is_fixed_sl_event(envelope: InboundEnvelope) -> bool:
    """Recognize only the exact plain-text group shortcut."""

    return (envelope.message_type == "group" and envelope.text.strip() == FIXED_SL_TRIGGER
            and not envelope.media and not envelope.reply_to and not envelope.forward_refs
            and not envelope.mentioned_account_ids)


def handle_fixed_sl(config, channel: SoyoQQChannel, napcat: NapCat,
                    envelope: InboundEnvelope) -> None:
    """Deliver ``#sl`` without waking DSH or involving a model.

    The inbound event is still in the journal until the platform attempt
    finishes.  We record the corpus row, perform one bounded platform
    attempt, retain the platform result in native outbound history, and then
    tombstone the inbound item.  Unknown outcomes are never retried
    automatically because a second fixed message could duplicate a
    successful platform send.
    """

    if not FIXED_SL_REPLY_ENABLED:
        channel.journal.append("fixed_sl_disabled", {
            "event_id": envelope.event_id, "route_id": envelope.route_id,
        })
        path = channel.journal.inbound_root / (channel.journal.event_key(envelope) + ".json")
        if path.exists():
            channel.journal.finish_inbound(path, envelope, "fixed_sl_disabled")
        return

    publication_id = "qq-fixed-sl-" + hashlib.sha256(envelope.event_id.encode("utf-8")).hexdigest()[:40]
    attempt_id = publication_id + "-attempt"
    status = "unknown"
    receipt_data = None
    try:
        try:
            record(config, envelope.as_dict())
        except Exception:
            # The durable channel spool is already the delivery fence.  A
            # memory-index write must not prevent this fixed compatibility
            # reply from reaching OneBot.
            log.warning("Fixed #sl inbound memory record deferred")
        response = napcat.send_fixed_sl_reply(envelope.target_id)
        receipt = classify_send_response(response, publication_id=publication_id, attempt_id=attempt_id)
        status = receipt.status
        receipt_data = receipt.as_dict()
        if receipt.status == "platform_accepted" and receipt.platform_message_id:
            try:
                memory_call(config, {
                    "action": "record_outbound", "route_id": envelope.route_id,
                    "sender_id": config["account_id"], "publication_id": publication_id,
                    "platform_message_id": receipt.platform_message_id,
                    "content": FIXED_SL_REPLY, "occurred_at": time.time(),
                })
            except Exception:
                log.warning("Fixed #sl outbound history record deferred")
        log.info("Fixed #sl reply outcome=%s event_id=%s", receipt.status, envelope.event_id)
    except Exception as error:
        receipt_data = {"status": status, "error_type": type(error).__name__}
        log.warning("Fixed #sl reply failed (%s) event_id=%s", type(error).__name__, envelope.event_id)
    channel.journal.append("fixed_sl_result", {
        "event_id": envelope.event_id, "route_id": envelope.route_id,
        "status": status, "receipt": receipt_data,
    })
    path = channel.journal.inbound_root / (channel.journal.event_key(envelope) + ".json")
    if path.exists():
        channel.journal.finish_inbound(path, envelope, "fixed_sl_" + status)


class NativeHost:
    def __init__(self, config):
        self.config = config
        self.client = private_client(config, timeout=httpx.Timeout(180.0, connect=10.0, write=10.0, pool=10.0))

    def request(self, path, body=None):
        response = self.client.post(path, json=body or {})
        response.raise_for_status()
        value = response.json()
        return value

    def post_event(self, envelope):
        # The durable inbound spool is the source fence. Context construction,
        # user-turn indexing and social side effects belong to the native host,
        # after admission, and must not hold the OneBot submitter open here.
        # The QQ adapter speaks the same normalized channel API as the
        # character runtime.  The private legacy aliases remain available for
        # recovery, but new input goes through the canonical event resource.
        result = self.request("/v1/channels/qq/events", {"envelope": envelope, "context": {}})
        return PortResult(result["kind"], payload={key: value for key, value in result.items() if key != "kind"})

    def register_routes(self, routes, names, *, refresh=False):
        return self.request("/routes", {"routes": [{"route_id": row.route_id, "message_type": row.message_type,
            "target_id": row.target_id, "name": names.get(row.route_id, row.target_id),
            "members": sorted(row.allowed_sender_ids)} for row in routes], "refresh": refresh})

    def observe(self, envelope):
        return self.request("/observe", {"envelope": envelope})

    def claim_outbox(self, *, wait_seconds=0):
        result = self.request("/v1/channels/qq/outbox", {"wait_seconds": int(wait_seconds)})
        return PortResult("items", payload={"items": result["items"]})

    def authorize_send(self, claim, part_index):
        result = self.request("/v1/channels/qq/outbox/authorize", {
            "publication_id": claim.publication_id, "attempt_id": claim.attempt_id,
            "part_index": int(part_index),
        })
        return result.get("kind") in {"accepted", "duplicate"}

    def post_receipt(self, publication_id, receipt):
        result = self.request("/v1/channels/qq/outbox/" + quote(str(publication_id), safe="") + "/receipt",
                             {"publication_id": publication_id, "receipt": dict(receipt)})
        return PortResult(result["kind"])


def queue_owner_notification(config, *, event_id: str, text: str) -> None:
    """Queue a deterministic private publication; the QQ worker is the only sender."""
    owner = next((str(value) for value in config.get("admin_ids", config.get("memory_private_peers", [])) if qq_id(value)), "")
    if not owner or not text.strip():
        return
    publication_id = "platform-event-" + hashlib.sha256(str(event_id).encode()).hexdigest()[:40]
    root = Path(config["publication_root"]); root.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = root / (hashlib.sha256(publication_id.encode()).hexdigest() + ".json")
    if path.exists():
        return
    SoyoQQJournal.write_json(path, {"state": "pending", "publication_id": publication_id,
        "attempt_id": publication_id + "-attempt", "kind": "message", "account_id": config["account_id"],
        "route_id": "qq-private-" + owner, "target": {"type": "private", "id": owner},
        "text": text[:5000], "source": "native-platform-event", "event_id": str(event_id)})


def handle_platform_event(config, event: dict) -> None:
    """Persist notices/requests and perform only deployment-owned invite policy."""
    ptype = str(event.get("post_type") or "")
    event_id = str(event.get("request_id") or event.get("message_id") or event.get("time") or hashlib.sha256(json.dumps(event, sort_keys=True).encode()).hexdigest()[:40])
    route = "qq-platform-events"
    memory_call(config, {"action": "platform_event", "route_id": route, "sender_id": str(event.get("user_id") or config["account_id"]), "event": event})
    if ptype == "request":
        request_type, sub_type = str(event.get("request_type") or ""), str(event.get("sub_type") or "")
        flag, inviter, group_id = str(event.get("flag") or ""), qq_id(event.get("user_id")), qq_id(event.get("group_id"))
        if request_type == "group" and sub_type == "invite" and flag and group_id:
            admins = {str(value) for value in config.get("admin_ids", config.get("memory_private_peers", []))}
            if inviter in admins and config.get("auto_approve_admin_invites", False):
                native_tool_call(config, {"action": "set_group_add_request", "params": {"flag": flag, "sub_type": "invite", "approve": True}, "sender_id": inviter, "route_id": route})
            else:
                queue_owner_notification(config, event_id=event_id, text=f"[加群邀请] QQ {inviter or '未知'} 邀请我加入群 {group_id}。请在 owner 会话确认同意或拒绝；不会因普通正文自动获得权限。")
        elif request_type == "friend":
            queue_owner_notification(config, event_id=event_id, text=f"[好友请求] 收到 QQ {inviter or '未知'} 的好友请求。请在 owner 会话确认；不会自动同意。")
    elif ptype == "notice":
        notice = str(event.get("notice_type") or "")
        if notice == "group_increase":
            # Membership churn is an observed platform fact, not an owner
            # notification. Invites/friend requests are actionable; joins are
            # visible in the native events pane and remain silent by default.
            return
        elif notice == "group_recall":
            # The event is retained/flagged in the native corpus; no model wake.
            return


def other_gateway_idle(config):
    # A new distribution has no production systemd unit binding. Refuse a live
    # legacy writer instead of inventing one or stopping another user's process.
    unit = config.get("competing_unit")
    if not unit or os.name == "nt":
        import psutil
        for process in psutil.process_iter(["pid", "name"]):
            if process.pid == os.getpid() or "python" not in (process.info["name"] or "").lower():
                continue
            try:
                command = process.cmdline()
                if "hermes_cli.main" in command and "gateway" in command:
                    raise RuntimeError("Legacy Hermes writer is active; stop it explicitly before starting native QQ")
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return
    env = os.environ.copy()
    deployment_uid = int(config.get("competing_user_uid", uid()))
    # Direct-root system service still checks the deployment user's old
    # Hermes writer, not root's unrelated user manager.
    env["XDG_RUNTIME_DIR"] = f"/run/user/{deployment_uid}"
    env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path=/run/user/{deployment_uid}/bus"
    command = ["systemctl", "--user", "show", unit, "-p", "ActiveState"]
    if is_root() and deployment_uid != 0:
        import pwd
        account = pwd.getpwuid(deployment_uid)
        env["HOME"] = account.pw_dir
        # Recent systemd rejects cross-user --user transport even with the
        # correct socket address. Query as that user; this never starts it.
        command = ["/usr/sbin/runuser", "-u", account.pw_name, "--", *command]
    result = subprocess.run(command,
                            capture_output=True, text=True, timeout=5, check=True, env=env)
    if result.stdout.strip() not in {"ActiveState=inactive", "ActiveState=failed"}:
        raise RuntimeError("Competing Gateway is active or unknown; refusing OneBot writer")


def wait_transport(label, call, config, timeout_key="host_ready_timeout_seconds"):
    """Retry a transport call while the peer is still starting; never mask auth errors."""
    timeout = max(0.0, float(config.get(timeout_key, 90)))
    deadline = time.monotonic() + timeout
    delay = 1.0
    while True:
        try:
            return call()
        except (httpx.TransportError, httpx.TimeoutException, OSError) as error:
            if time.monotonic() + delay > deadline:
                raise
            log.warning("%s not ready (%s); retrying in %.0fs", label, type(error).__name__, delay)
            time.sleep(delay)
            delay = min(5.0, delay * 2)


async def serve(config):
    await asyncio.to_thread(other_gateway_idle, config)
    stop = asyncio.Event()
    inbound_ready = asyncio.Event()
    # Inbound media is cached when the event arrives, independent of whether a
    # later turn, @ mention or action delegation ever asks to understand it.
    media_cache_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="soyo-media-cache")
    inbound_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="soyo-inbound-submit")
    outbox_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="soyo-outbox-writer")
    event_gate = asyncio.Semaphore(32)
    event_tasks: set[asyncio.Task] = set()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT, *((signal.SIGBREAK,) if hasattr(signal, 'SIGBREAK') else ())):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))
    napcat, host = NapCat(config), NativeHost(config)
    transport_connected = False
    routes = await asyncio.to_thread(wait_transport, "NapCat", napcat.routes, config)
    await asyncio.to_thread(wait_transport, "DSH host",
                            lambda: host.request("/v1/channels/qq/status"), config)
    try:
        await asyncio.wait_for(asyncio.to_thread(host.register_routes, routes, napcat.names), timeout=5)
    except Exception as error:
        # The host can keep its last registered routes; a slow receipt recovery
        # must not prevent the single QQ writer from starting.
        log.warning("DSH route registration deferred (%s); using host's existing routes", type(error).__name__)
    social_groups = tuple(str(group_id) for group_id in config.get("qq_social_group_ids", ()))
    log.info("DSH QQ admission: authorized routes=%d; social groups=%d", len(routes), len(social_groups))
    with SoyoQQChannel(config=ChannelConfig(
                           config["account_id"],
                           chunk_delay_seconds=config.get("chunk_delay_seconds", 0.6),
                           reply_part_chars=config.get("reply_part_chars", 1800),
                           max_reply_parts=config.get("max_reply_parts", 64),
                           attachment_root=config.get("media_root", ""),
                           social_group_ids=social_groups),
                       routes=routes,
                       data_root=config["channel_root"]) as channel:
        # Preserve old unsent input as context only, never restart old reply obligations.
        for path in channel.journal.spool_list("inbound"):
            blob = channel.journal.read_json(path)
            envelope = InboundEnvelope.from_dict(blob["envelope"])
            channel.journal.append("inbound_restart_context", {"item": blob})
            channel.journal.finish_inbound(path, envelope, "restart_context_only")

        async def tick():
            sync = 0
            while not stop.is_set():
                try:
                    inbound_ready.clear()
                    submit = functools.partial(channel.submit_pending_inbound, host,
                                               skip=is_fixed_sl_event,
                                               record_fn=lambda value: record(config, value))
                    await loop.run_in_executor(inbound_pool, submit)
                    if time.monotonic() >= sync:
                        try:
                            await asyncio.wait_for(asyncio.to_thread(host.request, "/sync", {"live": transport_connected}), timeout=5)
                        except Exception as error:
                            log.warning("DSH sync deferred (%s)", type(error).__name__)
                        sync = time.monotonic() + 10
                    health = channel.health_snapshot()
                    SoyoQQJournal.write_json(Path(config["status_file"]), {
                        "backend": "dsh", "state": "connected" if transport_connected else "connecting", "updated_at": time.time(),
                        "mention_only": not social_groups, "final_only": False, "publication_mode": "committed-stages", "routes": len(channel.routes),
                        "counters": {k: v for k, v in health.items() if k.startswith(("inbound_", "outbox_"))}})
                except RuntimeError:
                    stop.set()
                    raise
                except Exception as error:
                    log.warning("DSH boundary not ready (%s); no unfenced retry", type(error).__name__)
                try:
                    await asyncio.wait_for(inbound_ready.wait(), 0.4)
                except TimeoutError:
                    pass

        async def refresh_routes():
            while not stop.is_set():
                try:
                    await asyncio.wait_for(stop.wait(), 300)
                    return
                except TimeoutError:
                    pass
                try:
                    current_routes = await asyncio.to_thread(napcat.routes)
                    channel.replace_routes(current_routes)
                    await asyncio.wait_for(asyncio.to_thread(
                        host.register_routes, current_routes, napcat.names, refresh=True), timeout=5)
                except Exception as error:
                    log.warning("DSH route refresh deferred (%s)", type(error).__name__)

        async def outbox_tick():
            # The outbox has its own writer-checked loop. Inbound spooling,
            # route refresh and systemd probing must not delay a finished QQ
            # publication by a whole tick. The idle check runs inside the same
            # dedicated thread so a saturated default executor (ambient /observe
            # calls) can never stall publishing.
            def outbox_cycle():
                other_gateway_idle(config)
                return channel.poll_outbox(host, napcat, wait_seconds=int(config.get("outbox_wait_seconds", 5)))
            while not stop.is_set():
                try:
                    started = time.monotonic()
                    receipts = await loop.run_in_executor(outbox_pool, outbox_cycle)
                    elapsed = time.monotonic() - started
                    if elapsed > 4:
                        log.warning("DSH outbox poll slow (%.1fs); host may be busy", elapsed)
                    for receipt in receipts:
                        log.info("DSH QQ publication outcome=%s", receipt.status)
                except RuntimeError:
                    stop.set()
                    raise
                except Exception as error:
                    log.warning("DSH outbox poll failed (%s); no unfenced retry", type(error).__name__)
                try:
                    await asyncio.wait_for(stop.wait(), 0.2)
                except TimeoutError:
                    pass

        async def handle_admitted(envelope: InboundEnvelope) -> None:
            async with event_gate:
                if is_fixed_sl_event(envelope):
                    await asyncio.to_thread(handle_fixed_sl, config, channel, napcat, envelope)
                    return
                cached = envelope.as_dict()
                if envelope.media:
                    def _precache(value=cached):
                        try:
                            result = precache_media(config, value, read_media)
                            if result["missed"]:
                                log.warning("Inbound media cache deferred: %s", result["missed"])
                        except Exception:
                            log.warning("Inbound media cache deferred")
                    media_cache_pool.submit(_precache)
                try:
                    await asyncio.to_thread(host.request, "/observe", {"envelope": cached})
                except httpx.HTTPError:
                    log.warning("Native source projection deferred; durable corpus retained")

        def schedule_admitted(envelope: InboundEnvelope) -> None:
            task = asyncio.create_task(handle_admitted(envelope))
            event_tasks.add(task)
            task.add_done_callback(event_tasks.discard)

        ticker = asyncio.create_task(tick())
        outbox_ticker = asyncio.create_task(outbox_tick())
        route_ticker = asyncio.create_task(refresh_routes())
        catchup_done = False
        try:
            while not stop.is_set():
                await asyncio.to_thread(other_gateway_idle, config)
                kwargs = {"open_timeout": 15, "ping_interval": 20, "max_size": 4 * 1024 * 1024}
                signature = inspect.signature(websockets.connect).parameters
                kwargs["additional_headers" if "additional_headers" in signature else "extra_headers"] = {
                    "Authorization": "Bearer " + config["onebot_token"]}
                if "proxy" in signature:
                    kwargs["proxy"] = None
                try:
                    async with websockets.connect(config["ws_url"], **kwargs) as socket:
                        transport_connected = True
                        log.info("DSH OneBot transport connected; no Hermes agent loop")
                        if config.get("catchup_enabled") and not catchup_done:
                            try:
                                policy = CatchupPolicy(
                                    route_ids=tuple(route.route_id for route in routes if route.message_type == "group"),
                                    lookback_hours=float(config.get("catchup_hours", 1.0)),
                                )
                                totals = await asyncio.to_thread(CatchupRunner(channel, policy).run, NapCatHistory(napcat))
                                catchup_done = True
                                log.info("DSH QQ bounded historical context catch-up: %s", totals)
                                await asyncio.to_thread(host.request, "/sync")
                            except Exception as error:
                                log.warning("QQ historical context catch-up deferred (%s)", type(error).__name__)
                        while not stop.is_set():
                            try:
                                raw = await asyncio.wait_for(socket.recv(), 1)
                            except TimeoutError:
                                continue
                            event = json.loads(raw)
                            if event.get("post_type") != "message":
                                async def platform_task(value=event):
                                    async with event_gate:
                                        try:
                                            await asyncio.to_thread(handle_platform_event, config, value)
                                        except Exception:
                                            log.warning("Platform event was not persisted")
                                task = asyncio.create_task(platform_task())
                                event_tasks.add(task); task.add_done_callback(event_tasks.discard)
                                continue
                            decision = await asyncio.to_thread(channel.ingest_onebot_event, event)
                            if decision.accepted:
                                inbound_ready.set()
                                envelope = decision.envelope
                                if envelope is not None:
                                    # Admission is already durable; all work
                                    # after it is bounded and cannot stall WS recv.
                                    schedule_admitted(envelope)
                except Exception as error:
                    transport_connected = False
                    log.warning("OneBot disconnected (%s); reconnect without history replay", type(error).__name__)
                    try:
                        await asyncio.wait_for(stop.wait(), 3)
                    except TimeoutError:
                        pass
        finally:
            stop.set()
            route_ticker.cancel()
            await ticker
            await outbox_ticker
            await asyncio.gather(route_ticker, return_exceptions=True)
            if event_tasks:
                await asyncio.gather(*event_tasks, return_exceptions=True)
            media_cache_pool.shutdown(wait=False, cancel_futures=True)
            inbound_pool.shutdown(wait=False, cancel_futures=True)
            outbox_pool.shutdown(wait=False, cancel_futures=True)
            napcat.client.close()
            host.client.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--preflight", action="store_true")
    args = parser.parse_args()
    config = private_config(args.config)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.preflight:
        napcat, host = NapCat(config), NativeHost(config)
        try:
            routes = napcat.routes()
            native = host.request("/health")
            print(json.dumps({"napcat_identity_verified": True, "authorized_routes": len(routes),
                              "native": native, "ws_opened": False, "qq_sends": 0}))
        finally:
            napcat.client.close()
            host.client.close()
    else:
        from soyo.platform import file_lock, protect
        cache = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / ".cache"))) / "Agent-for-qqbot" / "writer-locks"
        cache.mkdir(parents=True, mode=0o700, exist_ok=True); protect(cache, directory=True)
        lock = cache / (hashlib.sha256(config["account_id"].encode("ascii")).hexdigest() + ".lock")
        with file_lock(lock, blocking=False):
            asyncio.run(serve(config))


if __name__ == "__main__":
    main()
