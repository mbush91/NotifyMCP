import json
import threading
import uuid
from types import SimpleNamespace

import pytest

from notifymcp.config import MqttSettings
from notifymcp.questions import ask_over_mqtt

SETTINGS = MqttSettings("mqtt://localhost", None, None, "notify/test",
                        "localhost", 1883, False, 30, 1)


class FakeClient:
    def __init__(self, replies=()):
        self.replies = replies
        self.events = []
        self.reason = SimpleNamespace(is_failure=False)

    def connect(self, *args):
        return 0

    def loop_start(self):
        self.on_connect(self, None, None, self.reason, None)

    def subscribe(self, topic, qos):
        self.events.append(("subscribe", topic))
        self.response_topic = topic
        self.on_subscribe(self, None, 1, [self.reason], None)
        return 0, 1

    def publish(self, topic, payload, qos, retain):
        data = json.loads(payload)
        self.events.append((data["type"], topic))
        if data["type"] == "question":
            for reply in self.replies:
                self.on_message(self, None, SimpleNamespace(
                    topic=self.response_topic, retain=False, payload=json.dumps(reply).encode(),
                ))
        return SimpleNamespace(rc=0, wait_for_publish=lambda **kw: None,
                               is_published=lambda: True)

    def unsubscribe(self, topic):
        self.events.append(("unsubscribe", topic))

    def disconnect(self):
        self.events.append(("disconnect", ""))

    def loop_stop(self):
        pass


def reply(message):
    return {"version": 1, "response_id": str(uuid.uuid4()), "message": message}


def ask(fake, **kwargs):
    return ask_over_mqtt(SETTINGS, "Question?", timeout_seconds=0.03,
                         quiet_seconds=0.01, max_collection_seconds=0.05,
                         client_factory=lambda *args: fake, **kwargs)


def test_subscribes_first_collects_and_deduplicates():
    first = reply("yes")
    second = reply("also this")
    fake = FakeClient([first, first, {"bad": True}, second])
    result = ask(fake)
    assert result["status"] == "answered"
    assert [r["message"] for r in result["responses"]] == ["yes", "also this"]
    assert [e[0] for e in fake.events] == [
        "subscribe", "question", "closed", "unsubscribe", "disconnect",
    ]
    assert fake.events[0][1] == f"notify/test/responses/{result['question_id']}"
    assert fake.events[1][1] == f"notify/test/questions/{result['question_id']}"


def test_timeout_closes_and_unsubscribes():
    fake = FakeClient()
    result = ask(fake)
    assert result["status"] == "timeout"
    assert result["responses"] == []
    assert fake.events[-2][0] == "unsubscribe"


def test_cancellation_does_not_publish():
    stop = threading.Event()
    stop.set()
    fake = FakeClient()
    assert ask(fake, cancelled=stop)["status"] == "cancelled"
    assert all(e[0] != "question" for e in fake.events)


def test_invalid_timeout_rejected():
    with pytest.raises(ValueError, match="timeout_seconds"):
        ask_over_mqtt(SETTINGS, "Question?", timeout_seconds=0)
