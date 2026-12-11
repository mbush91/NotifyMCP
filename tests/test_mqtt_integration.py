"""Exercise the wire protocol against a real Mosquitto broker."""
import json
import shutil
import socket
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import paho.mqtt.client as mqtt
import pytest

from notifymcp.config import MqttSettings
from notifymcp.questions import ask_over_mqtt


@pytest.fixture
def broker():
    executable = shutil.which("mosquitto")
    if executable is None:
        pytest.skip("Install mosquitto to run real MQTT integration tests")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    with subprocess.Popen(
        [executable, "-p", str(port)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ) as process:
        try:
            for _ in range(100):
                if process.poll() is not None:
                    pytest.fail("Mosquitto exited before accepting connections")
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                        break
                except OSError:
                    time.sleep(0.05)
            else:
                pytest.fail("Mosquitto did not start")
            yield MqttSettings(
                f"mqtt://127.0.0.1:{port}", None, None, "notify/test",
                "127.0.0.1", port, False, 30, 5,
            )
        finally:
            process.terminate()
            process.wait(timeout=5)


def test_real_broker_concurrent_questions_and_rolling_window(broker):
    phone = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    subscribed = threading.Event()
    timers = []
    closures = set()
    all_closed = threading.Event()

    def on_connect(client, userdata, flags, reason_code, properties):
        client.subscribe("notify/test/questions/+", qos=1)

    def on_subscribe(client, userdata, mid, reason_codes, properties):
        subscribed.set()

    def on_message(client, userdata, message):
        event = json.loads(message.payload)
        question_id = message.topic.rsplit("/", 1)[1]
        if event["type"] == "closed":
            closures.add(question_id)
            if len(closures) == 2:
                all_closed.set()
            return
        target = f"notify/test/responses/{question_id}"
        first = {"version": 1, "response_id": str(uuid.uuid4()),
                 "message": event["message"], "device_id": "test-phone"}
        second = {"version": 1, "response_id": str(uuid.uuid4()),
                  "message": "follow-up", "device_id": "test-phone"}
        client.publish(target, json.dumps(first), qos=1)
        client.publish(target, json.dumps(first), qos=1)
        timer = threading.Timer(0.5, client.publish, args=(target, json.dumps(second), 1))
        timers.append(timer)
        timer.start()

    phone.on_connect = on_connect
    phone.on_subscribe = on_subscribe
    phone.on_message = on_message
    phone.connect(broker.host, broker.port)
    phone.loop_start()
    try:
        assert subscribed.wait(5)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(
                    ask_over_mqtt, broker, question,
                    timeout_seconds=5, quiet_seconds=0.9, max_collection_seconds=3,
                )
                for question in ("question A", "question B")
            ]
            results = [future.result(timeout=15) for future in futures]
        for question, result in zip(("question A", "question B"), results, strict=True):
            assert result["status"] == "answered"
            assert [r["message"] for r in result["responses"]] == [question, "follow-up"]
        assert results[0]["question_id"] != results[1]["question_id"]
        assert all_closed.wait(5)
        assert closures == {r["question_id"] for r in results}
    finally:
        for timer in timers:
            timer.cancel()
            timer.join()
        phone.disconnect()
        phone.loop_stop()


def test_real_broker_no_response(broker):
    result = ask_over_mqtt(
        broker, "No listener", timeout_seconds=0.2, quiet_seconds=0.1,
        max_collection_seconds=0.5,
    )
    assert result["status"] == "timeout"
    assert result["response_count"] == 0
