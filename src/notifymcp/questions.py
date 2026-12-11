from __future__ import annotations

import json
import math
import queue
import threading
import time
import uuid
from typing import Any

import paho.mqtt.client as mqtt

from .config import MqttSettings
from .publisher import MqttPublishError


def _duration(value: float, name: str, maximum: float) -> None:
    if not math.isfinite(value) or not 0 < value <= maximum:
        raise ValueError(f"{name} must be positive and at most {maximum:g}")


def _response(payload: bytes) -> dict[str, str] | None:
    try:
        data = json.loads(payload)
        if not isinstance(data, dict) or data.get("version") != 1:
            return None
        message_id = str(uuid.UUID(data["response_id"]))
        message = data["message"]
        if not isinstance(message, str) or not message.strip():
            return None
        result = {"response_id": message_id, "message": message}
        if isinstance(data.get("device_id"), str):
            result["device_id"] = data["device_id"]
        return result
    except (ValueError, TypeError, KeyError, AttributeError):
        return None


def ask_over_mqtt(
    settings: MqttSettings,
    question: str,
    *,
    timeout_seconds: float = 300,
    quiet_seconds: float = 30,
    max_collection_seconds: float = 120,
    cancelled: threading.Event | None = None,
    client_factory: Any = mqtt.Client,
) -> dict[str, Any]:
    """Subscribe before publishing; collect distinct replies until a quiet period."""
    if not question.strip():
        raise ValueError("question must not be empty")
    _duration(timeout_seconds, "timeout_seconds", 3600)
    _duration(quiet_seconds, "quiet_seconds", 300)
    _duration(max_collection_seconds, "max_collection_seconds", 600)
    if max_collection_seconds < quiet_seconds:
        raise ValueError("max_collection_seconds must be at least quiet_seconds")
    if any(c in settings.topic for c in ("+", "#", "\x00")):
        raise ValueError("MQTT_TOPIC must be a concrete topic")

    stop = cancelled if cancelled is not None else threading.Event()
    question_id = str(uuid.uuid4())
    request_topic = f"{settings.topic}/questions/{question_id}"
    response_topic = f"{settings.topic}/responses/{question_id}"
    client = client_factory(mqtt.CallbackAPIVersion.VERSION2)
    ready = threading.Event()
    errors: queue.Queue[str] = queue.Queue()
    incoming: queue.Queue[tuple[float, dict[str, str]]] = queue.Queue()
    responses: list[dict[str, str]] = []
    seen: set[str] = set()
    started = False
    published = False
    status = "error"

    def on_connect(client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            errors.put(f"MQTT connect rejected: {reason_code}")
            ready.set()
            return
        rc, _mid = client.subscribe(response_topic, qos=1)
        if rc != mqtt.MQTT_ERR_SUCCESS:
            errors.put(f"MQTT subscribe failed: {rc}")
            ready.set()

    def on_subscribe(client, userdata, mid, reason_codes, properties):
        if not reason_codes or any(code.is_failure for code in reason_codes):
            errors.put("MQTT subscription rejected")
        ready.set()

    def on_message(client, userdata, message):
        if message.topic == response_topic and not message.retain:
            reply = _response(message.payload)
            if reply is not None:
                incoming.put((time.monotonic(), reply))

    client.on_connect = on_connect
    client.on_subscribe = on_subscribe
    client.on_message = on_message

    def check_error():
        try:
            error = errors.get_nowait()
        except queue.Empty:
            return
        raise MqttPublishError(error)

    def send(payload):
        info = client.publish(request_topic, json.dumps(payload), qos=1, retain=False)
        if info.rc != mqtt.MQTT_ERR_SUCCESS:
            raise MqttPublishError(f"MQTT publish failed: {info.rc}")
        info.wait_for_publish(timeout=settings.publish_timeout_seconds)
        if not info.is_published():
            raise MqttPublishError("MQTT publish acknowledgement timed out")

    try:
        if settings.username is not None:
            client.username_pw_set(settings.username, settings.password)
        if settings.use_tls:
            client.tls_set()
        client.connect_timeout = settings.publish_timeout_seconds
        rc = client.connect(settings.host, settings.port, settings.keepalive_seconds)
        if rc != mqtt.MQTT_ERR_SUCCESS:
            raise MqttPublishError(f"MQTT connect failed: {rc}")
        client.loop_start()
        started = True
        setup_deadline = time.monotonic() + settings.publish_timeout_seconds
        while not ready.is_set():
            if stop.is_set():
                return {"question_id": question_id, "status": "cancelled", "responses": [],
                        "response_count": 0}
            remaining = setup_deadline - time.monotonic()
            if remaining <= 0:
                raise MqttPublishError("MQTT subscription acknowledgement timed out")
            ready.wait(min(remaining, 0.2))
        check_error()

        if stop.is_set():
            status = "cancelled"
        else:
            first_deadline = time.monotonic() + timeout_seconds
            deadline = first_deadline
            hard_deadline = None
            wall = time.time()
            published = True
            send({
                "version": 1, "type": "question", "message": question,
                "first_response_deadline": wall + timeout_seconds,
                "expires_at": wall + timeout_seconds + max_collection_seconds,
            })
            while not stop.is_set():
                check_error()
                remaining = deadline - time.monotonic()
                try:
                    if remaining <= 0:
                        received, reply = incoming.get_nowait()
                    else:
                        received, reply = incoming.get(timeout=min(remaining, 0.2))
                except queue.Empty:
                    if time.monotonic() >= deadline:
                        break
                    continue
                if received > deadline:
                    break
                if reply["response_id"] in seen:
                    continue
                seen.add(reply["response_id"])
                responses.append(reply)
                if hard_deadline is None:
                    hard_deadline = received + max_collection_seconds
                deadline = min(received + quiet_seconds, hard_deadline)
            status = "cancelled" if stop.is_set() else ("answered" if responses else "timeout")
        return {
            "question_id": question_id, "status": status, "responses": responses,
            "response_count": len(responses),
        }
    finally:
        if published:
            try:
                send({"version": 1, "type": "closed", "status": status})
            except Exception:
                # The phone also has an absolute expiration if closure is missed.
                pass
        try:
            if started:
                client.unsubscribe(response_topic)
        finally:
            try:
                client.disconnect()
            finally:
                if started:
                    client.loop_stop()
