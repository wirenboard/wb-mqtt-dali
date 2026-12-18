import asyncio
import json
import logging
from unittest.mock import AsyncMock, Mock

import aiomqtt
import pytest
from paho.mqtt.client import topic_matches_sub

from wb.mqtt_dali.wbmqtt import (
    ControlError,
    ControlMeta,
    ControlState,
    Device,
    TranslatedTitle,
    remove_topics_by_driver,
)

# pylint: disable=redefined-outer-name,too-many-public-methods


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

    @property
    def messages(self):
        return MockMessageIterator(self)


@pytest.fixture
def mock_client():
    return MockMQTTClient()


class MockMQTTDispatcher:
    """Delivers the client's stored messages matching a new subscription and answers a client publish
    to a subscribed retain-hack topic, except the publishes counted in `unanswered_retain_hacks`.
    """

    def __init__(self, client):
        self.client = client
        self._subscriptions = {}
        self.unanswered_retain_hacks = set()
        self._retain_hack_count = 0
        client.publish.side_effect = self._on_client_publish

    def subscribed_topics(self):
        return set(self._subscriptions)

    async def subscribe(self, topic, callback):
        # pylint: disable=protected-access
        self._subscriptions.setdefault(topic, []).append(callback)
        await self.client.subscribe(topic)
        for message in self.client._messages:
            if topic_matches_sub(topic, str(message.topic)):
                callback(message)

    async def unsubscribe(self, topic, callback=None):
        del callback
        self._subscriptions.pop(topic, None)
        await self.client.unsubscribe(topic)

    def _on_client_publish(self, topic, payload=None, **_kwargs):
        if topic.startswith("/wbretainhack/") and topic in self._subscriptions:
            self._retain_hack_count += 1
            if self._retain_hack_count not in self.unanswered_retain_hacks:
                for callback in list(self._subscriptions[topic]):
                    callback(aiomqtt.Message(topic, payload.encode(), 0, False, 0, None))


@pytest.fixture
def mock_dispatcher(mock_client):
    return MockMQTTDispatcher(mock_client)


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


class TestDevice:
    @pytest.mark.asyncio
    async def test_initialization(self, mock_client):
        # pylint: disable=protected-access
        device = Device(mock_client, "test_device", "test_driver", "Test Device")
        await device.initialize()

        assert device._base_topic == "/devices/test_device"
        assert device._device_title.en == "Test Device"
        assert device._driver_name == "test_driver"
        assert len(device._controls) == 0

        assert mock_client.publish.call_count >= 1
        meta_calls = [
            c
            for c in mock_client.publish.call_args_list
            if "/devices/test_device/meta" in str(c[0][0]) and "/controls" not in str(c[0][0])
        ]
        assert len(meta_calls) == 1
        meta_json = json.loads(meta_calls[0][0][1])
        assert meta_json["driver"] == "test_driver"
        assert meta_json["title"]["en"] == "Test Device"

    @pytest.mark.asyncio
    async def test_create_control(self, mock_client):
        # pylint: disable=protected-access
        device = Device(mock_client, "test_device", "test_driver", "Test Device")
        await device.initialize()
        mock_client.publish.reset_mock()

        meta = ControlMeta(title="Test Control", control_type="switch", order=1)
        await device.create_control("ctrl1", meta, "1")

        assert "ctrl1" in device._controls
        assert device._controls["ctrl1"].value == "1"
        assert device._controls["ctrl1"].meta.title.en == "Test Control"
        assert device._controls["ctrl1"].meta.control_type == "switch"

        assert mock_client.publish.call_count == 2

    @pytest.mark.asyncio
    async def test_set_control_value(self, mock_client):
        # pylint: disable=protected-access
        device = Device(mock_client, "test_device", "test_driver", "Test Device")
        await device.initialize()
        mock_client.publish.reset_mock()

        meta = ControlMeta(title="Test")
        await device.create_control("ctrl1", meta, "initial")
        mock_client.publish.reset_mock()

        await device.set_control_value("ctrl1", "updated")

        assert device._controls["ctrl1"].value == "updated"
        mock_client.publish.assert_called_once_with(
            "/devices/test_device/controls/ctrl1", "updated", retain=True
        )

    @pytest.mark.asyncio
    async def test_set_control_value_no_change(self, mock_client):
        device = Device(mock_client, "test_device", "test_driver", "Test Device")
        await device.initialize()

        meta = ControlMeta(title="Test")
        await device.create_control("ctrl1", meta, "value")
        mock_client.publish.reset_mock()

        await device.set_control_value("ctrl1", "value")

        mock_client.publish.assert_not_called()

    @pytest.mark.asyncio
    async def test_set_control_value_force(self, mock_client):
        device = Device(mock_client, "test_device", "test_driver", "Test Device")
        await device.initialize()

        meta = ControlMeta(title="Test")
        await device.create_control("ctrl1", meta, "value")
        mock_client.publish.reset_mock()

        await device.set_control_value("ctrl1", "value", force=True)

        mock_client.publish.assert_called_once_with(
            "/devices/test_device/controls/ctrl1", "value", retain=True
        )

    @pytest.mark.asyncio
    async def test_set_control_value_undeclared(self, mock_client, caplog):
        device = Device(mock_client, "test_device", "test_driver", "Test Device")
        await device.initialize()
        mock_client.publish.reset_mock()

        with caplog.at_level(logging.DEBUG):
            await device.set_control_value("nonexistent", "value")

        mock_client.publish.assert_not_called()
        assert "Can't set value of undeclared control" in caplog.text

    @pytest.mark.asyncio
    async def test_set_control_read_only(self, mock_client):
        # pylint: disable=protected-access
        device = Device(mock_client, "test_device", "test_driver", "Test Device")
        await device.initialize()

        meta = ControlMeta(title="Test", read_only=False)
        await device.create_control("ctrl1", meta, "value")
        mock_client.publish.reset_mock()

        await device.set_control_read_only("ctrl1", True)

        assert device._controls["ctrl1"].meta.read_only is True
        assert mock_client.publish.call_count == 1

    @pytest.mark.asyncio
    async def test_set_control_read_only_no_change(self, mock_client):
        device = Device(mock_client, "test_device", "test_driver", "Test Device")
        await device.initialize()

        meta = ControlMeta(title="Test", read_only=True)
        await device.create_control("ctrl1", meta, "value")
        mock_client.publish.reset_mock()

        await device.set_control_read_only("ctrl1", True)

        mock_client.publish.assert_not_called()

    @pytest.mark.asyncio
    async def test_set_control_title(self, mock_client):
        # pylint: disable=protected-access
        device = Device(mock_client, "test_device", "test_driver", "Test Device")
        await device.initialize()

        meta = ControlMeta(title="Old Title")
        await device.create_control("ctrl1", meta, "value")
        mock_client.publish.reset_mock()

        await device.set_control_title("ctrl1", "New Title")

        assert device._controls["ctrl1"].meta.title.en == "New Title"
        assert mock_client.publish.call_count == 1

    @pytest.mark.asyncio
    async def test_set_control_title_no_change(self, mock_client):
        device = Device(mock_client, "test_device", "test_driver", "Test Device")
        await device.initialize()

        meta = ControlMeta(title="Same Title")
        await device.create_control("ctrl1", meta, "value")
        mock_client.publish.reset_mock()

        await device.set_control_title("ctrl1", "Same Title")

        mock_client.publish.assert_not_called()

    @pytest.mark.asyncio
    async def test_set_control_error(self, mock_client):
        # pylint: disable=protected-access
        device = Device(mock_client, "test_device", "test_driver", "Test Device")
        await device.initialize()

        meta = ControlMeta(title="Test")
        await device.create_control("ctrl1", meta, "value")
        mock_client.publish.reset_mock()

        await device.set_control_error("ctrl1", ControlError.READ)

        error_calls = [
            c
            for c in mock_client.publish.call_args_list
            if len(c[0]) > 0 and c[0][0] == "/devices/test_device/controls/ctrl1/meta/error"
        ]
        assert len(error_calls) == 1
        assert error_calls[0][0][1] == "r"
        assert device._controls["ctrl1"].error == ControlError.READ

    @pytest.mark.asyncio
    async def test_set_control_error_clears(self, mock_client):
        # pylint: disable=protected-access
        device = Device(mock_client, "test_device", "test_driver", "Test Device")
        await device.initialize()

        meta = ControlMeta(title="Test")
        await device.create_control("ctrl1", meta, "value")
        await device.set_control_error("ctrl1", ControlError.READ)
        mock_client.publish.reset_mock()

        await device.set_control_value("ctrl1", "new_value")

        error_calls = [
            c
            for c in mock_client.publish.call_args_list
            if len(c[0]) > 0 and c[0][0] == "/devices/test_device/controls/ctrl1/meta/error"
        ]
        assert len(error_calls) == 1
        assert error_calls[0][0][1] is None
        assert device._controls["ctrl1"].error == ControlError(0)

    @pytest.mark.asyncio
    async def test_set_control_error_nonexistent(self, mock_client):
        device = Device(mock_client, "test_device", "test_driver", "Test Device")
        await device.initialize()
        mock_client.publish.reset_mock()

        await device.set_control_error("nonexistent", ControlError.READ)

        mock_client.publish.assert_not_called()

    @pytest.mark.asyncio
    async def test_set_control_error_publishes_flag_string(self, mock_client):
        """set_control_error serializes the flag to the wire chars; a combined
        READ|WRITE flag publishes "rw", and the empty flag clears the topic."""
        # pylint: disable=protected-access
        device = Device(mock_client, "test_device", "test_driver", "Test Device")
        await device.initialize()
        await device.create_control("ctrl1", ControlMeta(title="Test"), "value")
        error_topic = "/devices/test_device/controls/ctrl1/meta/error"

        mock_client.publish.reset_mock()
        await device.set_control_error("ctrl1", ControlError.READ | ControlError.WRITE)
        combined_calls = [c for c in mock_client.publish.call_args_list if c[0][0] == error_topic]
        assert combined_calls[0][0][1] == "rw"

        mock_client.publish.reset_mock()
        await device.set_control_error("ctrl1", ControlError(0))
        clear_calls = [c for c in mock_client.publish.call_args_list if c[0][0] == error_topic]
        assert clear_calls[0][0][1] is None
        assert device._controls["ctrl1"].error == ControlError(0)

    @pytest.mark.asyncio
    async def test_remove_control(self, mock_client):
        # pylint: disable=protected-access
        device = Device(mock_client, "test_device", "test_driver", "Test Device")
        await device.initialize()

        meta = ControlMeta(title="Test")
        await device.create_control("ctrl1", meta, "value")
        mock_client.publish.reset_mock()

        await device.remove_control("ctrl1")

        assert "ctrl1" not in device._controls
        assert mock_client.publish.call_count == 3
        mock_client.publish.assert_any_call("/devices/test_device/controls/ctrl1", None, retain=True)
        mock_client.publish.assert_any_call(
            "/devices/test_device/controls/ctrl1/meta/error", None, retain=True
        )
        mock_client.publish.assert_any_call("/devices/test_device/controls/ctrl1/meta", None, retain=True)

    @pytest.mark.asyncio
    async def test_remove_control_nonexistent(self, mock_client):
        device = Device(mock_client, "test_device", "test_driver", "Test Device")
        await device.initialize()
        mock_client.publish.reset_mock()

        await device.remove_control("nonexistent")

        mock_client.publish.assert_not_called()

    @pytest.mark.asyncio
    async def test_republish_control(self, mock_client):
        device = Device(mock_client, "test_device", "test_driver", "Test Device")
        await device.initialize()

        meta = ControlMeta(title="Test", control_type="switch")
        await device.create_control("ctrl1", meta, "1")
        mock_client.publish.reset_mock()

        await device.republish_control("ctrl1")

        assert mock_client.publish.call_count == 2

    @pytest.mark.asyncio
    async def test_republish_control_nonexistent(self, mock_client):
        device = Device(mock_client, "test_device", "test_driver", "Test Device")
        await device.initialize()
        mock_client.publish.reset_mock()

        await device.republish_control("nonexistent")

        mock_client.publish.assert_not_called()

    @pytest.mark.asyncio
    async def test_republish_device(self, mock_client):
        device = Device(mock_client, "test_device", "test_driver", "Test Device")
        await device.initialize()

        meta1 = ControlMeta(title="Control 1")
        meta2 = ControlMeta(title="Control 2")
        await device.create_control("ctrl1", meta1, "val1")
        await device.create_control("ctrl2", meta2, "val2")
        mock_client.publish.reset_mock()

        await device.republish_device()

        assert mock_client.publish.call_count >= 5

    @pytest.mark.asyncio
    async def test_remove_device(self, mock_client):
        # pylint: disable=protected-access
        device = Device(mock_client, "test_device", "test_driver", "Test Device")
        await device.initialize()

        meta1 = ControlMeta(title="Control 1")
        meta2 = ControlMeta(title="Control 2")
        await device.create_control("ctrl1", meta1, "val1")
        await device.create_control("ctrl2", meta2, "val2")
        mock_client.publish.reset_mock()

        await device.remove_device()

        assert len(device._controls) == 0
        assert mock_client.publish.call_count >= 5

    @pytest.mark.asyncio
    async def test_publish_control_meta_full(self, mock_client):
        device = Device(mock_client, "test_device", "test_driver", "Test Device")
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
            for c in mock_client.publish.call_args_list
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

    @pytest.mark.asyncio
    async def test_publish_control_meta_empty_enum(self, mock_client):
        device = Device(mock_client, "test_device", "test_driver", "Test Device")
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
            for c in mock_client.publish.call_args_list
            if "/meta" in str(c[0][0]) and "controls" in str(c[0][0])
        ]
        assert len(meta_calls) > 0

        meta_json = json.loads(meta_calls[0][0][1])
        assert meta_json["title"]["en"] == "Full Control"
        assert meta_json["enum"] == {"100": {"en": "100"}, "200": {"en": "200"}}

    @pytest.mark.asyncio
    async def test_publish_control_meta_minimal(self, mock_client):
        device = Device(mock_client, "test_device", "test_driver", "Test Device")
        await device.initialize()

        meta = ControlMeta()
        await device.create_control("ctrl1", meta, "value")

        meta_calls = [
            c
            for c in mock_client.publish.call_args_list
            if "/meta" in str(c[0][0]) and "controls" in str(c[0][0])
        ]
        assert len(meta_calls) > 0

        meta_json = json.loads(meta_calls[0][0][1])
        assert meta_json["type"] == "value"
        assert meta_json["readonly"] is False
        assert "title" not in meta_json
        assert "order" not in meta_json

    def test_get_control_base_topic(self, mock_client):
        # pylint: disable=protected-access
        device = Device(mock_client, "test_device", "test_driver", "Test Device")
        topic = device._get_control_base_topic("my_control")
        assert topic == "/devices/test_device/controls/my_control"

    @pytest.mark.asyncio
    async def test_device_meta_format(self, mock_client):
        device = Device(mock_client, "test_device", "test_driver", "Test Device")
        await device.initialize()

        meta_calls = [c for c in mock_client.publish.call_args_list if c[0][0] == "/devices/test_device/meta"]
        assert len(meta_calls) == 1

        meta_json = json.loads(meta_calls[0][0][1])
        assert "driver" in meta_json
        assert "title" in meta_json
        assert meta_json["driver"] == "test_driver"
        assert meta_json["title"]["en"] == "Test Device"
        assert meta_calls[0][1]["retain"] is True

    @pytest.mark.asyncio
    async def test_device_meta_without_title(self, mock_client):
        device = Device(mock_client, "test_device", "test_driver")
        await device.initialize()

        meta_calls = [c for c in mock_client.publish.call_args_list if c[0][0] == "/devices/test_device/meta"]
        assert len(meta_calls) == 1

        meta_json = json.loads(meta_calls[0][0][1])
        assert "driver" in meta_json
        assert "title" not in meta_json
        assert meta_json["driver"] == "test_driver"

    @pytest.mark.asyncio
    async def test_remove_device_clears_meta(self, mock_client):
        device = Device(mock_client, "test_device", "test_driver", "Test Device")
        await device.initialize()
        mock_client.publish.reset_mock()

        await device.remove_device()

        clear_calls = [
            c
            for c in mock_client.publish.call_args_list
            if c[0][0] == "/devices/test_device/meta" and c[0][1] is None
        ]
        assert len(clear_calls) == 1


def _own_meta(driver="wb-mqtt-dali"):
    return json.dumps({"driver": driver}).encode()


def _add_device(client, name, meta, controls=("ch1",)):
    client.add_message(f"/devices/{name}/meta", meta)
    for control in controls:
        client.add_message(f"/devices/{name}/controls/{control}", b"1")
        client.add_message(f"/devices/{name}/controls/{control}/meta", b'{"type":"value"}')
    return {f"/devices/{name}/meta"} | {
        f"/devices/{name}/controls/{control}{suffix}" for control in controls for suffix in ("", "/meta")
    }


def _cleared_topics(client):
    cleared = []
    for call in client.publish.call_args_list:
        if call.args[1] is None:
            assert call.kwargs["retain"] is True
            cleared.append(call.args[0])
    return cleared


def _topics(mock):
    return [call.args[0] for call in mock.call_args_list if not call.args[0].startswith("/wbretainhack/")]


class TestRemoveTopicsByDriver:
    @pytest.mark.asyncio
    async def test_clears_every_topic_of_own_devices_only(self, mock_dispatcher, mock_client):
        """Two own devices, one of another driver and a wb-mqtt-serial one named wb-dali_42:
        everything of the own devices is cleared, nothing of the others."""
        own_topics = _add_device(mock_client, "dali_1", _own_meta(), ("ch1", "ch2"))
        own_topics |= _add_device(mock_client, "dali_2", _own_meta())
        _add_device(mock_client, "other_device", _own_meta("other-driver"))
        _add_device(mock_client, "wb-dali_42", _own_meta("wb-modbus"))

        await remove_topics_by_driver(mock_dispatcher, "wb-mqtt-dali")

        cleared = _cleared_topics(mock_client)
        assert len(cleared) == len(own_topics)
        assert set(cleared) == own_topics

    @pytest.mark.asyncio
    async def test_each_own_device_is_collected_separately(self, mock_dispatcher, mock_client):
        """Three own devices: each is subscribed, collected with its own retain hack and
        unsubscribed in turn; the topics of all three are cleared."""
        names = ["dali_1", "dali_2", "dali_3"]
        own_topics = set()
        for name in names:
            own_topics |= _add_device(mock_client, name, _own_meta())

        await remove_topics_by_driver(mock_dispatcher, "wb-mqtt-dali")

        device_topics = [f"/devices/{name}/#" for name in names]
        assert _topics(mock_client.subscribe) == ["/devices/+/meta", *device_topics]
        assert _topics(mock_client.unsubscribe) == ["/devices/+/meta", *device_topics]
        hacks = [call.args[0] for call in mock_client.publish.call_args_list if call.args[1] == "2"]
        assert len(hacks) == 4
        assert set(_cleared_topics(mock_client)) == own_topics

    @pytest.mark.asyncio
    async def test_every_collection_subscribes_the_retain_hack_first(self, mock_dispatcher, mock_client):
        """In both rounds: retain hack subscribed, collected topics subscribed, hack published,
        then both unsubscribed; the clears go out only after that."""
        _add_device(mock_client, "dali_1", _own_meta(), ())
        calls = Mock()
        calls.attach_mock(mock_client.subscribe, "subscribe")
        calls.attach_mock(mock_client.unsubscribe, "unsubscribe")
        calls.attach_mock(mock_client.publish, "publish")

        await remove_topics_by_driver(mock_dispatcher, "wb-mqtt-dali")

        recorded = [
            (
                call[0],
                "hack" if call.args[0].startswith("/wbretainhack/") else call.args[0],
            )
            for call in calls.mock_calls
        ]
        expected = []
        for collected in ("/devices/+/meta", "/devices/dali_1/#"):
            expected += [
                ("subscribe", "hack"),
                ("subscribe", collected),
                ("publish", "hack"),
                ("unsubscribe", collected),
                ("unsubscribe", "hack"),
            ]
        expected.append(("publish", "/devices/dali_1/meta"))
        assert recorded == expected

    @pytest.mark.asyncio
    async def test_root_meta_naming_no_driver_or_unreadable_does_not_make_a_device_own(
        self, mock_dispatcher, mock_client
    ):
        """Root metas without driver, with another driver, with broken JSON, non-object JSON
        or non-UTF-8 bytes: no device is taken as own, round 2 never starts, nothing is cleared.
        """
        _add_device(mock_client, "no_driver", b'{"title": {"en": "x"}}')
        _add_device(mock_client, "other", _own_meta("other-driver"))
        _add_device(mock_client, "broken", b'{"driver": "wb-mqtt-dali"')
        _add_device(mock_client, "not_object", b'["wb-mqtt-dali"]')
        _add_device(mock_client, "not_utf8", b"\xff\xfe")

        await remove_topics_by_driver(mock_dispatcher, "wb-mqtt-dali")

        assert _topics(mock_client.subscribe) == ["/devices/+/meta"]
        assert not _cleared_topics(mock_client)

    @pytest.mark.asyncio
    async def test_unanswered_retain_hack_in_round_one_ends_the_cleanup(
        self, mock_dispatcher, mock_client, caplog
    ):
        """The retain hack of round 1 never comes back: one warning, nothing is cleared and the
        cleanup returns normally without subscriptions left."""
        _add_device(mock_client, "dali_1", _own_meta())
        mock_dispatcher.unanswered_retain_hacks = {1}

        with caplog.at_level(logging.WARNING):
            await remove_topics_by_driver(mock_dispatcher, "wb-mqtt-dali", timeout=0.05)

        assert [record.getMessage() for record in caplog.records] == ["Retain hack timeout"]
        assert not _cleared_topics(mock_client)
        assert not mock_dispatcher.subscribed_topics()

    @pytest.mark.asyncio
    async def test_unanswered_retain_hack_of_a_device_clears_it_and_ends_the_cleanup(
        self, mock_dispatcher, mock_client, caplog
    ):
        """Three own devices, the retain hack of the second never comes back: the first two are
        cleared, the third is not collected, the cleanup returns normally."""
        cleared = _add_device(mock_client, "dali_1", _own_meta())
        cleared |= _add_device(mock_client, "dali_2", _own_meta())
        _add_device(mock_client, "dali_3", _own_meta())
        mock_dispatcher.unanswered_retain_hacks = {3}

        with caplog.at_level(logging.WARNING):
            await remove_topics_by_driver(mock_dispatcher, "wb-mqtt-dali", timeout=0.05)

        assert [record.getMessage() for record in caplog.records] == ["Retain hack timeout"]
        assert set(_cleared_topics(mock_client)) == cleared
        assert _topics(mock_client.subscribe) == ["/devices/+/meta", "/devices/dali_1/#", "/devices/dali_2/#"]
        assert not mock_dispatcher.subscribed_topics()


class TestIntegration:  # pylint: disable=too-few-public-methods
    @pytest.mark.asyncio
    async def test_device_lifecycle(self, mock_client):
        # pylint: disable=protected-access
        device = Device(mock_client, "test_dev", "test_driver", "Test Device")
        await device.initialize()

        meta1 = ControlMeta(title="Switch", control_type="switch")
        meta2 = ControlMeta(title="Brightness", control_type="range")
        await device.create_control("switch", meta1, "0")
        await device.create_control("brightness", meta2, "50")

        assert len(device._controls) == 2

        await device.set_control_value("switch", "1")
        await device.set_control_value("brightness", "75")

        assert device._controls["switch"].value == "1"
        assert device._controls["brightness"].value == "75"

        publish_count_before = mock_client.publish.call_count
        await device.republish_device()
        assert mock_client.publish.call_count > publish_count_before

        await device.remove_control("brightness")
        assert len(device._controls) == 1
        assert "brightness" not in device._controls

        await device.remove_device()
        assert len(device._controls) == 0
