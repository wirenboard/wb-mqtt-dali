import asyncio
import json
import logging
from unittest.mock import AsyncMock

import aiomqtt
from paho.mqtt.client import topic_matches_sub

from wb.mqtt_dali.wbmqtt import (
    MQTT_PUBLISH_TIMEOUT_S,
    ControlError,
    ControlMeta,
    ControlState,
    Device,
    PublishPolicy,
    TranslatedTitle,
    make_mqtt_client,
    remove_topics_by_driver,
)

from ._virtual_time import VirtualTimeTestCase

# pylint: disable=too-many-public-methods


class MockMessageIterator:
    def __init__(self, client):
        self.client = client
        self.local_index = 0

    async def __aenter__(self):
        self.local_index = 0
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        pass

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self.local_index < len(self.client._messages):
            message = self.client._messages[self.local_index]
            self.local_index += 1
            await asyncio.sleep(0.01)
            return message
        raise StopAsyncIteration


class MockMQTTClient:
    def __init__(self):
        self.publish = AsyncMock()
        self.subscribe = AsyncMock()
        self.unsubscribe = AsyncMock()
        self._messages = []
        self._message_index = 0

    def add_message(self, topic: str, payload: bytes = b""):
        self._messages.append(aiomqtt.Message(topic, payload, 0, False, 0, None))

    def stored_messages(self):
        return list(self._messages)

    @property
    def messages(self):
        return MockMessageIterator(self)


class MockMQTTDispatcher:
    """Delivers the client's stored messages matching a new subscription and answers a publish
    to a subscribed retain-hack topic, except the publishes counted in `unanswered_retain_hacks`."""

    def __init__(self, client):
        self.client = client
        self._subscriptions = {}
        self.unanswered_retain_hacks = set()
        self._retain_hack_count = 0

    def subscribed_topics(self):
        return set(self._subscriptions)

    async def subscribe(self, topics, callback):
        topic_list = [topics] if isinstance(topics, str) else list(topics)
        for topic in topic_list:
            self._subscriptions.setdefault(topic, []).append(callback)
        await self.client.subscribe(topics if isinstance(topics, str) else topic_list)
        self._deliver_stored(topic_list, callback)

    async def unsubscribe(self, topics, callback=None):
        del callback
        topic_list = [topics] if isinstance(topics, str) else list(topics)
        for topic in topic_list:
            self._subscriptions.pop(topic, None)
        await self.client.unsubscribe(topics if isinstance(topics, str) else topic_list)

    async def publish(self, topic, payload=None, **kwargs):
        await self.client.publish(topic, payload, **kwargs)
        if topic.startswith("/wbretainhack/") and topic in self._subscriptions:
            self._retain_hack_count += 1
            if self._retain_hack_count not in self.unanswered_retain_hacks:
                for callback in list(self._subscriptions[topic]):
                    callback(aiomqtt.Message(topic, payload.encode(), 0, False, 0, None))

    def _deliver_stored(self, topics, callback):
        for message in self.client.stored_messages():
            if any(topic_matches_sub(topic, str(message.topic)) for topic in topics):
                callback(message)


class TestControlMeta:
    def test_default_initialization(self):
        meta = ControlMeta()
        assert meta.title is None
        assert meta.control_type == "value"
        assert meta.order is None
        assert meta.read_only is False

    def test_full_initialization(self):
        meta = ControlMeta(title="Test Control", control_type="switch", order=1, read_only=True)
        assert meta.title.en == "Test Control"
        assert meta.control_type == "switch"
        assert meta.order == 1
        assert meta.read_only is True

    def test_partial_initialization(self):
        meta = ControlMeta(title="Partial", order=5)
        assert meta.title.en == "Partial"
        assert meta.control_type == "value"
        assert meta.order == 5
        assert meta.read_only is False


class TestControlState:
    def test_initialization(self):
        meta = ControlMeta(
            title="Test",
            control_type="text",
            order=2,
            read_only=True,
            enum={"100": TranslatedTitle("aaa")},
            minimum=200,
            maximum=100,
        )
        state = ControlState(meta, "test_value")

        assert state.value == "test_value"
        assert state.meta.title.en == "Test"
        assert state.meta.control_type == "text"
        assert state.meta.order == 2
        assert state.meta.read_only is True
        assert state.meta.enum == {"100": TranslatedTitle("aaa")}
        assert state.meta.minimum == 200
        assert state.meta.maximum == 100

    def test_meta_is_copied(self):
        meta = ControlMeta(title="Original")
        state = ControlState(meta, "value")

        meta.title.en = "Modified"

        assert state.meta.title.en == "Original"

    def test_default_error_is_empty_flag(self):
        state = ControlState(ControlMeta(), "value")
        assert state.error == ControlError(0)
        assert not state.error


class TestControlError:
    def test_to_mqtt(self):
        """The flag serializes to the WB wire chars in a fixed r-then-w order; the
        empty flag serializes to the empty string."""
        assert ControlError.READ.to_mqtt() == "r"
        assert ControlError.WRITE.to_mqtt() == "w"
        assert (ControlError.READ | ControlError.WRITE).to_mqtt() == "rw"
        assert (ControlError.WRITE | ControlError.READ).to_mqtt() == "rw"
        assert ControlError(0).to_mqtt() == ""
        assert str(ControlError.READ | ControlError.WRITE) == "rw"

    def test_empty_flag_is_falsy(self):
        assert not ControlError(0)
        assert ControlError.READ


class MockMqttTestCase(VirtualTimeTestCase):
    def setUp(self):
        self.mock_client = MockMQTTClient()
        self.mock_dispatcher = MockMQTTDispatcher(self.mock_client)


class TestDevice(MockMqttTestCase):
    async def test_initialization(self):
        # pylint: disable=protected-access
        device = Device(self.mock_dispatcher, "test_device", "test_driver", "Test Device")
        await device.initialize()

        assert device._base_topic == "/devices/test_device"
        assert device.title.en == "Test Device"
        assert device._driver_name == "test_driver"
        assert len(device.control_ids) == 0

        assert self.mock_client.publish.call_count >= 1
        meta_calls = [
            c
            for c in self.mock_client.publish.call_args_list
            if "/devices/test_device/meta" in str(c[0][0]) and "/controls" not in str(c[0][0])
        ]
        assert len(meta_calls) == 1
        meta_json = json.loads(meta_calls[0][0][1])
        assert meta_json["driver"] == "test_driver"
        assert meta_json["title"]["en"] == "Test Device"

    async def test_create_control(self):
        # pylint: disable=protected-access
        device = Device(self.mock_dispatcher, "test_device", "test_driver", "Test Device")
        await device.initialize()
        self.mock_client.publish.reset_mock()

        meta = ControlMeta(title="Test Control", control_type="switch", order=1)
        await device.create_control("ctrl1", meta, "1")

        assert "ctrl1" in device.control_ids
        assert device._controls["ctrl1"].value == "1"
        assert device._controls["ctrl1"].meta.title.en == "Test Control"
        assert device._controls["ctrl1"].meta.control_type == "switch"

        assert self.mock_client.publish.call_count == 2

    async def test_set_control_value(self):
        # pylint: disable=protected-access
        device = Device(self.mock_dispatcher, "test_device", "test_driver", "Test Device")
        await device.initialize()
        self.mock_client.publish.reset_mock()

        meta = ControlMeta(title="Test")
        await device.create_control("ctrl1", meta, "initial")
        self.mock_client.publish.reset_mock()

        await device.set_control_value("ctrl1", "updated")

        assert device._controls["ctrl1"].value == "updated"
        self.mock_client.publish.assert_called_once_with(
            "/devices/test_device/controls/ctrl1", "updated", qos=1, retain=True
        )

    async def test_set_control_value_no_change(self):
        device = Device(self.mock_dispatcher, "test_device", "test_driver", "Test Device")
        await device.initialize()

        meta = ControlMeta(title="Test")
        await device.create_control("ctrl1", meta, "value")
        self.mock_client.publish.reset_mock()

        await device.set_control_value("ctrl1", "value")

        self.mock_client.publish.assert_not_called()

    async def test_set_control_value_undeclared(self):
        device = Device(self.mock_dispatcher, "test_device", "test_driver", "Test Device")
        await device.initialize()
        self.mock_client.publish.reset_mock()

        with self.assertLogs(level=logging.DEBUG) as logs:
            await device.set_control_value("nonexistent", "value")

        self.mock_client.publish.assert_not_called()
        assert "Can't set value of undeclared control" in "\n".join(logs.output)

    async def test_set_control_state_drops_repeated_value(self):
        device = Device(self.mock_dispatcher, "test_device", "test_driver", "Test Device")
        await device.initialize()
        await device.create_control("ctrl1", ControlMeta(control_type="switch"), "0")
        self.mock_client.publish.reset_mock()

        await device.set_control_state("ctrl1", "1", ControlError.NONE)
        self.mock_client.publish.assert_called_once_with(
            "/devices/test_device/controls/ctrl1", "1", qos=1, retain=True
        )
        self.mock_client.publish.reset_mock()

        await device.set_control_state("ctrl1", "1", ControlError.NONE)

        self.mock_client.publish.assert_not_called()

    async def test_set_control_state_republishes_repeated_value_when_policy_is_always(self):
        """The repeat goes out and stays retained: the policy and retain are separate axes."""
        device = Device(self.mock_dispatcher, "test_device", "test_driver", "Test Device")
        await device.initialize()
        await device.create_control(
            "long_press1", ControlMeta(control_type="switch"), "0", PublishPolicy.ALWAYS
        )
        await device.set_control_state("long_press1", "1", ControlError.NONE)
        self.mock_client.publish.reset_mock()

        await device.set_control_state("long_press1", "1", ControlError.NONE)

        self.mock_client.publish.assert_called_once_with(
            "/devices/test_device/controls/long_press1", "1", qos=1, retain=True
        )

    async def test_set_control_value_republishes_repeated_value_when_policy_is_always(self):
        """The policy governs the plain value path too, with no force from the caller."""
        device = Device(self.mock_dispatcher, "test_device", "test_driver", "Test Device")
        await device.initialize()
        await device.create_control("ctrl1", ControlMeta(), "value", PublishPolicy.ALWAYS)
        self.mock_client.publish.reset_mock()

        await device.set_control_value("ctrl1", "value")

        self.mock_client.publish.assert_called_once_with(
            "/devices/test_device/controls/ctrl1", "value", qos=1, retain=True
        )

    async def test_creating_a_pushbutton_publishes_only_its_meta(self):
        """A button has no state to declare: a payload on its value topic would read as a press,
        so creating one publishes the meta alone - even when a past press is passed as its value."""
        device = Device(self.mock_dispatcher, "test_device", "test_driver", "Test Device")
        await device.initialize()
        self.mock_client.publish.reset_mock()

        await device.create_control("off", ControlMeta(control_type="pushbutton"), "1")

        assert [call.args[0] for call in self.mock_client.publish.await_args_list] == [
            "/devices/test_device/controls/off/meta"
        ]

    async def test_pushbutton_publishes_every_update_unretained_without_a_policy(self):
        """A pushbutton's type alone sends the repeat out, unretained and with no policy."""
        device = Device(self.mock_dispatcher, "test_device", "test_driver", "Test Device")
        await device.initialize()
        await device.create_control("short_press1", ControlMeta(control_type="pushbutton"), "0")
        self.mock_client.publish.reset_mock()

        await device.set_control_state("short_press1", "1", ControlError.NONE)
        await device.set_control_state("short_press1", "1", ControlError.NONE)

        assert (
            self.mock_client.publish.call_args_list
            == [(("/devices/test_device/controls/short_press1", "1"), {"qos": 1, "retain": False})] * 2
        )

    async def test_set_control_state_publishes_the_value_under_a_raised_error(self):
        """A read that produced a value and still reports a failure: both reach the wire, the
        error last -- it carries the news, the value on its own would look freshly confirmed.
        """
        device = Device(self.mock_dispatcher, "test_device", "test_driver", "Test Device")
        await device.initialize()
        await device.create_control("ctrl1", ControlMeta(), "0")
        self.mock_client.publish.reset_mock()

        await device.set_control_state("ctrl1", "42", ControlError.READ)

        assert self.mock_client.publish.call_args_list == [
            (("/devices/test_device/controls/ctrl1", "42"), {"qos": 1, "retain": True}),
            (("/devices/test_device/controls/ctrl1/meta/error", "r"), {"qos": 1, "retain": True}),
        ]

    async def test_set_control_state_clears_the_error_before_the_new_value(self):
        """The successful read behind a failed one: /meta/error is cleared first, so no
        subscriber sees the fresh value while the stale error still stands next to it."""
        device = Device(self.mock_dispatcher, "test_device", "test_driver", "Test Device")
        await device.initialize()
        await device.create_control("ctrl1", ControlMeta(), "0")
        await device.set_control_state("ctrl1", "42", ControlError.READ)
        self.mock_client.publish.reset_mock()

        await device.set_control_state("ctrl1", "43", ControlError.NONE)

        assert self.mock_client.publish.call_args_list == [
            (("/devices/test_device/controls/ctrl1/meta/error", None), {"qos": 1, "retain": True}),
            (("/devices/test_device/controls/ctrl1", "43"), {"qos": 1, "retain": True}),
        ]

    async def test_set_control_state_leaves_a_standing_error_untouched(self):
        """A value that changed while the same error still stands touches the value topic
        alone: the error is compared, so it is neither republished nor cleared by a value."""
        device = Device(self.mock_dispatcher, "test_device", "test_driver", "Test Device")
        await device.initialize()
        await device.create_control("ctrl1", ControlMeta(), "0")
        await device.set_control_state("ctrl1", "42", ControlError.READ)
        self.mock_client.publish.reset_mock()

        await device.set_control_state("ctrl1", "43", ControlError.READ)

        assert self.mock_client.publish.call_args_list == [
            (("/devices/test_device/controls/ctrl1", "43"), {"qos": 1, "retain": True})
        ]

    async def test_set_control_state_without_a_value_keeps_the_value_topic(self):
        """A control with nothing to show reports its error alone: publishing the missing value
        would delete the retained message, and the cached value stands."""
        device = Device(self.mock_dispatcher, "test_device", "test_driver", "Test Device")
        await device.initialize()
        await device.create_control("ctrl1", ControlMeta(), "42")
        self.mock_client.publish.reset_mock()

        await device.set_control_state("ctrl1", None, ControlError.READ)

        assert self.mock_client.publish.call_args_list == [
            (("/devices/test_device/controls/ctrl1/meta/error", "r"), {"qos": 1, "retain": True})
        ]
        self.mock_client.publish.reset_mock()

        await device.set_control_state("ctrl1", "42", ControlError.NONE)

        assert self.mock_client.publish.call_args_list == [
            (("/devices/test_device/controls/ctrl1/meta/error", None), {"qos": 1, "retain": True})
        ]

    async def test_unconfirmed_publish_is_logged_once_and_republished(self):
        """The broker never confirms the first publish: it is logged in one line naming the
        topic, and the value stays uncommitted, so the next identical update publishes it."""
        device = Device(self.mock_dispatcher, "test_device", "test_driver", "Test Device")
        await device.initialize()
        await device.create_control("ctrl1", ControlMeta(), "0")
        self.mock_client.publish.reset_mock()
        self.mock_client.publish.side_effect = [aiomqtt.MqttError("Operation timed out"), None]

        with self.assertLogs(level=logging.DEBUG) as logs:
            await device.set_control_state("ctrl1", "42", ControlError.NONE)

        assert [
            record.getMessage() for record in logs.records if record.getMessage().startswith("Not published")
        ] == ['Not published "/devices/test_device/controls/ctrl1": Operation timed out']

        await device.set_control_state("ctrl1", "42", ControlError.NONE)

        assert (
            self.mock_client.publish.call_args_list
            == [(("/devices/test_device/controls/ctrl1", "42"), {"qos": 1, "retain": True})] * 2
        )

    async def test_unconfirmed_value_and_error_are_republished(self):
        """The broker never confirms the first publish of the value, then of the error: neither is
        committed, so the next identical update of each publishes it again."""
        device = Device(self.mock_dispatcher, "test_device", "test_driver", "Test Device")
        await device.initialize()
        await device.create_control("ctrl1", ControlMeta(), "0")
        self.mock_client.publish.reset_mock()
        self.mock_client.publish.side_effect = [aiomqtt.MqttError("Operation timed out"), None]

        await device.set_control_value("ctrl1", "42")
        await device.set_control_value("ctrl1", "42")

        assert (
            self.mock_client.publish.call_args_list
            == [(("/devices/test_device/controls/ctrl1", "42"), {"qos": 1, "retain": True})] * 2
        )

        self.mock_client.publish.reset_mock()
        self.mock_client.publish.side_effect = [aiomqtt.MqttError("Operation timed out"), None]

        await device.set_control_error("ctrl1", ControlError.READ)
        await device.set_control_error("ctrl1", ControlError.READ)

        assert (
            self.mock_client.publish.call_args_list
            == [(("/devices/test_device/controls/ctrl1/meta/error", "r"), {"qos": 1, "retain": True})] * 2
        )

    async def test_set_control_read_only(self):
        # pylint: disable=protected-access
        device = Device(self.mock_dispatcher, "test_device", "test_driver", "Test Device")
        await device.initialize()

        meta = ControlMeta(title="Test", read_only=False)
        await device.create_control("ctrl1", meta, "value")
        self.mock_client.publish.reset_mock()

        await device.set_control_read_only("ctrl1", True)

        assert device._controls["ctrl1"].meta.read_only is True
        assert self.mock_client.publish.call_count == 1

    async def test_set_control_read_only_no_change(self):
        device = Device(self.mock_dispatcher, "test_device", "test_driver", "Test Device")
        await device.initialize()

        meta = ControlMeta(title="Test", read_only=True)
        await device.create_control("ctrl1", meta, "value")
        self.mock_client.publish.reset_mock()

        await device.set_control_read_only("ctrl1", True)

        self.mock_client.publish.assert_not_called()

    async def test_set_control_title(self):
        # pylint: disable=protected-access
        device = Device(self.mock_dispatcher, "test_device", "test_driver", "Test Device")
        await device.initialize()

        meta = ControlMeta(title="Old Title")
        await device.create_control("ctrl1", meta, "value")
        self.mock_client.publish.reset_mock()

        await device.set_control_title("ctrl1", "New Title")

        assert device._controls["ctrl1"].meta.title.en == "New Title"
        assert self.mock_client.publish.call_count == 1

    async def test_set_control_title_no_change(self):
        device = Device(self.mock_dispatcher, "test_device", "test_driver", "Test Device")
        await device.initialize()

        meta = ControlMeta(title="Same Title")
        await device.create_control("ctrl1", meta, "value")
        self.mock_client.publish.reset_mock()

        await device.set_control_title("ctrl1", "Same Title")

        self.mock_client.publish.assert_not_called()

    async def test_set_control_error(self):
        # pylint: disable=protected-access
        device = Device(self.mock_dispatcher, "test_device", "test_driver", "Test Device")
        await device.initialize()

        meta = ControlMeta(title="Test")
        await device.create_control("ctrl1", meta, "value")
        self.mock_client.publish.reset_mock()

        await device.set_control_error("ctrl1", ControlError.READ)

        error_calls = [
            c
            for c in self.mock_client.publish.call_args_list
            if len(c[0]) > 0 and c[0][0] == "/devices/test_device/controls/ctrl1/meta/error"
        ]
        assert len(error_calls) == 1
        assert error_calls[0][0][1] == "r"
        assert device._controls["ctrl1"].error == ControlError.READ

    async def test_set_control_error_clears(self):
        # pylint: disable=protected-access
        device = Device(self.mock_dispatcher, "test_device", "test_driver", "Test Device")
        await device.initialize()

        meta = ControlMeta(title="Test")
        await device.create_control("ctrl1", meta, "value")
        await device.set_control_error("ctrl1", ControlError.READ)
        self.mock_client.publish.reset_mock()

        await device.set_control_value("ctrl1", "new_value")

        error_calls = [
            c
            for c in self.mock_client.publish.call_args_list
            if len(c[0]) > 0 and c[0][0] == "/devices/test_device/controls/ctrl1/meta/error"
        ]
        assert len(error_calls) == 1
        assert error_calls[0][0][1] is None
        assert device._controls["ctrl1"].error == ControlError(0)

    async def test_set_control_error_nonexistent(self):
        device = Device(self.mock_dispatcher, "test_device", "test_driver", "Test Device")
        await device.initialize()
        self.mock_client.publish.reset_mock()

        await device.set_control_error("nonexistent", ControlError.READ)

        self.mock_client.publish.assert_not_called()

    async def test_set_control_error_publishes_flag_string(self):
        """set_control_error serializes the flag to the wire chars; a combined
        READ|WRITE flag publishes "rw", and the empty flag clears the topic."""
        # pylint: disable=protected-access
        device = Device(self.mock_dispatcher, "test_device", "test_driver", "Test Device")
        await device.initialize()
        await device.create_control("ctrl1", ControlMeta(title="Test"), "value")
        error_topic = "/devices/test_device/controls/ctrl1/meta/error"

        self.mock_client.publish.reset_mock()
        await device.set_control_error("ctrl1", ControlError.READ | ControlError.WRITE)
        combined_calls = [c for c in self.mock_client.publish.call_args_list if c[0][0] == error_topic]
        assert combined_calls[0][0][1] == "rw"

        self.mock_client.publish.reset_mock()
        await device.set_control_error("ctrl1", ControlError(0))
        clear_calls = [c for c in self.mock_client.publish.call_args_list if c[0][0] == error_topic]
        assert clear_calls[0][0][1] is None
        assert device._controls["ctrl1"].error == ControlError(0)

    async def test_remove_control(self):
        device = Device(self.mock_dispatcher, "test_device", "test_driver", "Test Device")
        await device.initialize()

        meta = ControlMeta(title="Test")
        await device.create_control("ctrl1", meta, "value")
        self.mock_client.publish.reset_mock()

        await device.remove_control("ctrl1")

        assert "ctrl1" not in device.control_ids
        assert self.mock_client.publish.call_count == 3
        self.mock_client.publish.assert_any_call(
            "/devices/test_device/controls/ctrl1", None, qos=1, retain=True
        )
        self.mock_client.publish.assert_any_call(
            "/devices/test_device/controls/ctrl1/meta/error", None, qos=1, retain=True
        )
        self.mock_client.publish.assert_any_call(
            "/devices/test_device/controls/ctrl1/meta", None, qos=1, retain=True
        )

    async def test_removing_a_pushbutton_leaves_its_value_topic_alone(self):
        """Removal clears the button's meta topics, but its value topic holds nothing to delete
        and an empty payload there would read as a press."""
        device = Device(self.mock_dispatcher, "test_device", "test_driver", "Test Device")
        await device.initialize()
        await device.create_control("off", ControlMeta(control_type="pushbutton"), "")
        self.mock_client.publish.reset_mock()

        await device.remove_control("off")

        assert [call.args[0] for call in self.mock_client.publish.await_args_list] == [
            "/devices/test_device/controls/off/meta/error",
            "/devices/test_device/controls/off/meta",
        ]

    async def test_remove_control_nonexistent(self):
        device = Device(self.mock_dispatcher, "test_device", "test_driver", "Test Device")
        await device.initialize()
        self.mock_client.publish.reset_mock()

        await device.remove_control("nonexistent")

        self.mock_client.publish.assert_not_called()

    async def test_remove_device(self):
        device = Device(self.mock_dispatcher, "test_device", "test_driver", "Test Device")
        await device.initialize()

        meta1 = ControlMeta(title="Control 1")
        meta2 = ControlMeta(title="Control 2")
        await device.create_control("ctrl1", meta1, "val1")
        await device.create_control("ctrl2", meta2, "val2")
        self.mock_client.publish.reset_mock()

        await device.remove_device()

        assert len(device.control_ids) == 0
        assert self.mock_client.publish.call_count >= 5

    async def test_publish_control_meta_full(self):
        device = Device(self.mock_dispatcher, "test_device", "test_driver", "Test Device")
        await device.initialize()

        meta = ControlMeta(
            title="Full Control",
            control_type="temperature",
            order=3,
            read_only=True,
            enum={"100": TranslatedTitle("aaa")},
            minimum=200,
            maximum=100,
        )
        await device.create_control("ctrl1", meta, "25")

        meta_calls = [
            c
            for c in self.mock_client.publish.call_args_list
            if "/meta" in str(c[0][0]) and "controls" in str(c[0][0])
        ]
        assert len(meta_calls) > 0

        meta_json = json.loads(meta_calls[0][0][1])
        assert meta_json["type"] == "temperature"
        assert meta_json["readonly"] is True
        assert meta_json["title"]["en"] == "Full Control"
        assert meta_json["order"] == 3
        assert meta_json["enum"] == {"100": {"en": "aaa"}}
        assert meta_json["min"] == 200
        assert meta_json["max"] == 100

    async def test_publish_control_meta_empty_enum(self):
        device = Device(self.mock_dispatcher, "test_device", "test_driver", "Test Device")
        await device.initialize()

        meta = ControlMeta(
            title="Full Control",
            enum={
                "100": TranslatedTitle(),
                "200": None,
            },
        )
        await device.create_control("ctrl1", meta, "25")

        meta_calls = [
            c
            for c in self.mock_client.publish.call_args_list
            if "/meta" in str(c[0][0]) and "controls" in str(c[0][0])
        ]
        assert len(meta_calls) > 0

        meta_json = json.loads(meta_calls[0][0][1])
        assert meta_json["title"]["en"] == "Full Control"
        assert meta_json["enum"] == {"100": {"en": "100"}, "200": {"en": "200"}}

    async def test_publish_control_meta_minimal(self):
        device = Device(self.mock_dispatcher, "test_device", "test_driver", "Test Device")
        await device.initialize()

        meta = ControlMeta()
        await device.create_control("ctrl1", meta, "value")

        meta_calls = [
            c
            for c in self.mock_client.publish.call_args_list
            if "/meta" in str(c[0][0]) and "controls" in str(c[0][0])
        ]
        assert len(meta_calls) > 0

        meta_json = json.loads(meta_calls[0][0][1])
        assert meta_json["type"] == "value"
        assert meta_json["readonly"] is False
        assert "title" not in meta_json
        assert "order" not in meta_json

    def test_get_control_base_topic(self):
        # pylint: disable=protected-access
        device = Device(self.mock_dispatcher, "test_device", "test_driver", "Test Device")
        topic = device._get_control_base_topic("my_control")
        assert topic == "/devices/test_device/controls/my_control"

    async def test_device_meta_format(self):
        device = Device(self.mock_dispatcher, "test_device", "test_driver", "Test Device")
        await device.initialize()

        meta_calls = [
            c for c in self.mock_client.publish.call_args_list if c[0][0] == "/devices/test_device/meta"
        ]
        assert len(meta_calls) == 1

        meta_json = json.loads(meta_calls[0][0][1])
        assert "driver" in meta_json
        assert "title" in meta_json
        assert meta_json["driver"] == "test_driver"
        assert meta_json["title"]["en"] == "Test Device"
        assert meta_calls[0][1]["retain"] is True

    async def test_device_meta_without_title(self):
        device = Device(self.mock_dispatcher, "test_device", "test_driver")
        await device.initialize()

        meta_calls = [
            c for c in self.mock_client.publish.call_args_list if c[0][0] == "/devices/test_device/meta"
        ]
        assert len(meta_calls) == 1

        meta_json = json.loads(meta_calls[0][0][1])
        assert "driver" in meta_json
        assert "title" not in meta_json
        assert meta_json["driver"] == "test_driver"

    async def test_remove_device_clears_meta(self):
        device = Device(self.mock_dispatcher, "test_device", "test_driver", "Test Device")
        await device.initialize()
        self.mock_client.publish.reset_mock()

        await device.remove_device()

        clear_calls = [
            c
            for c in self.mock_client.publish.call_args_list
            if c[0][0] == "/devices/test_device/meta" and c[0][1] is None
        ]
        assert len(clear_calls) == 1


def _own_meta(driver="wb-mqtt-dali"):
    return json.dumps({"driver": driver}).encode()


class TestRemoveTopicsByDriver(MockMqttTestCase):
    def _add_device(self, name, meta, controls=("ch1",)):
        self.mock_client.add_message(f"/devices/{name}/meta", meta)
        for control in controls:
            self.mock_client.add_message(f"/devices/{name}/controls/{control}", b"1")
            self.mock_client.add_message(f"/devices/{name}/controls/{control}/meta", b'{"type":"value"}')
        return {f"/devices/{name}/meta"} | {
            f"/devices/{name}/controls/{control}{suffix}" for control in controls for suffix in ("", "/meta")
        }

    def _cleared_topics(self):
        cleared = []
        for call in self.mock_client.publish.call_args_list:
            if call.args[1] is None:
                assert call.kwargs["retain"] is True
                cleared.append(call.args[0])
        return cleared

    def _list_calls(self, mock):
        return [call.args[0] for call in mock.call_args_list if isinstance(call.args[0], list)]

    async def test_clears_every_topic_of_own_devices_only(self):
        """Two own devices, one of another driver and a wb-mqtt-serial one named wb-dali_42:
        everything of the own devices is cleared, nothing of the others."""
        own_topics = self._add_device("dali_1", _own_meta(), ("ch1", "ch2"))
        own_topics |= self._add_device("dali_2", _own_meta())
        self._add_device("other_device", _own_meta("other-driver"))
        self._add_device("wb-dali_42", _own_meta("wb-modbus"))

        await remove_topics_by_driver(self.mock_dispatcher, "wb-mqtt-dali")

        cleared = self._cleared_topics()
        assert len(cleared) == len(own_topics)
        assert set(cleared) == own_topics

    async def test_own_devices_are_collected_in_batches_of_twenty(self):
        """45 own devices: three batches of 20, 20 and 5, one subscribe and one unsubscribe each;
        the topics of all three are cleared."""
        names = [f"dali_{n}" for n in range(45)]
        own_topics = set()
        for name in names:
            own_topics |= self._add_device(name, _own_meta())

        await remove_topics_by_driver(self.mock_dispatcher, "wb-mqtt-dali")

        batches = [[f"/devices/{name}/#" for name in names[start : start + 20]] for start in (0, 20, 40)]
        assert self._list_calls(self.mock_client.subscribe) == [["/devices/+/meta"], *batches]
        assert self._list_calls(self.mock_client.unsubscribe) == [["/devices/+/meta"], *batches]
        assert set(self._cleared_topics()) == own_topics

    async def test_every_collection_subscribes_the_retain_hack_first(self):
        """In both rounds: retain hack subscribed, collected topics subscribed, hack published,
        then both unsubscribed; the clears go out only after that."""
        self._add_device("dali_1", _own_meta(), ())
        calls = []
        self.mock_client.subscribe.side_effect = lambda topic: calls.append(("subscribe", topic))
        self.mock_client.unsubscribe.side_effect = lambda topic: calls.append(("unsubscribe", topic))
        self.mock_client.publish.side_effect = lambda topic, payload, **kwargs: calls.append(
            ("publish", "hack" if topic.startswith("/wbretainhack/") else topic)
        )

        await remove_topics_by_driver(self.mock_dispatcher, "wb-mqtt-dali")

        hacks = [topic for call, topic in calls if call == "subscribe" and isinstance(topic, str)]
        assert len(hacks) == 2
        expected = []
        for hack, collected in zip(hacks, (["/devices/+/meta"], ["/devices/dali_1/#"])):
            expected += [
                ("subscribe", hack),
                ("subscribe", collected),
                ("publish", "hack"),
                ("unsubscribe", collected),
                ("unsubscribe", hack),
            ]
        expected.append(("publish", "/devices/dali_1/meta"))
        assert calls == expected

    async def test_root_meta_naming_no_driver_or_unreadable_does_not_make_a_device_own(self):
        """Root metas without driver, with another driver, with broken JSON, non-object JSON
        or non-UTF-8 bytes: no device is taken as own, round 2 never starts, nothing is cleared."""
        self._add_device("no_driver", b'{"title": {"en": "x"}}')
        self._add_device("other", _own_meta("other-driver"))
        self._add_device("broken", b'{"driver": "wb-mqtt-dali"')
        self._add_device("not_object", b'["wb-mqtt-dali"]')
        self._add_device("not_utf8", b"\xff\xfe")

        await remove_topics_by_driver(self.mock_dispatcher, "wb-mqtt-dali")

        assert self._list_calls(self.mock_client.subscribe) == [["/devices/+/meta"]]
        assert not self._cleared_topics()

    async def test_unanswered_retain_hack_in_round_one_ends_the_cleanup(self):
        """The retain hack of round 1 never comes back: one warning, nothing is cleared and the
        cleanup returns normally without subscriptions left."""
        self._add_device("dali_1", _own_meta())
        self.mock_dispatcher.unanswered_retain_hacks = {1}

        with self.assertLogs(level=logging.WARNING) as logs:
            await remove_topics_by_driver(self.mock_dispatcher, "wb-mqtt-dali")

        assert [record.getMessage() for record in logs.records] == ["Retain hack timeout"]
        assert not self._cleared_topics()
        assert not self.mock_dispatcher.subscribed_topics()

    async def test_unanswered_retain_hack_in_a_batch_clears_it_and_ends_the_cleanup(self):
        """45 own devices, the retain hack of the second batch never comes back: the first two
        batches are cleared, the third is not collected, the cleanup returns normally."""
        cleared_batches = set()
        for n in range(45):
            topics = self._add_device(f"dali_{n:02d}", _own_meta())
            if n < 40:
                cleared_batches |= topics
        self.mock_dispatcher.unanswered_retain_hacks = {3}

        with self.assertLogs(level=logging.WARNING) as logs:
            await remove_topics_by_driver(self.mock_dispatcher, "wb-mqtt-dali")

        assert [record.getMessage() for record in logs.records] == ["Retain hack timeout"]
        assert set(self._cleared_topics()) == cleared_batches
        assert not self.mock_dispatcher.subscribed_topics()


class TestIntegration(MockMqttTestCase):
    async def test_device_lifecycle(self):
        # pylint: disable=protected-access
        device = Device(self.mock_dispatcher, "test_dev", "test_driver", "Test Device")
        await device.initialize()

        meta1 = ControlMeta(title="Switch", control_type="switch")
        meta2 = ControlMeta(title="Brightness", control_type="range")
        await device.create_control("switch", meta1, "0")
        await device.create_control("brightness", meta2, "50")

        assert len(device.control_ids) == 2

        await device.set_control_value("switch", "1")
        await device.set_control_value("brightness", "75")

        assert device._controls["switch"].value == "1"
        assert device._controls["brightness"].value == "75"

        await device.remove_control("brightness")
        assert len(device.control_ids) == 1
        assert "brightness" not in device.control_ids

        await device.remove_device()
        assert len(device.control_ids) == 0


class TestMakeMqttClient(VirtualTimeTestCase):
    async def test_make_mqtt_client_bounds_the_wait_for_a_publish(self):
        """A publish awaiting its confirmation holds DevicePublisher's lock, so the client is
        built with an explicit timeout instead of aiomqtt's 10 s default. (The client binds the
        running loop at construction, hence the async test.)"""
        assert make_mqtt_client("tcp://localhost:1883").timeout == MQTT_PUBLISH_TIMEOUT_S
