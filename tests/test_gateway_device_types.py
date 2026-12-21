import asyncio
import json
import os
import shutil
import tempfile
import unittest
from typing import Optional
from unittest.mock import MagicMock

import aiomqtt

from wb.mqtt_dali.gateway import Gateway
from wb.mqtt_dali.mqtt_dispatcher import MQTTDispatcher

from ._broker_link_helpers import RecordingClient
from ._common_schema import load_common_schema

CONFIG_LOAD_TOPIC_PREFIX = "/rpc/v1/wb-mqtt-serial/config/Load/"
BUS = {"devices": [{"short": 5, "random": 123}]}


class SerialConfigClient(RecordingClient):
    """Answers wb-mqtt-serial config/Load with one device of the given type at slave id 234, without an id."""

    def __init__(self, device_type: str):
        super().__init__()
        self.serial_config = {
            "config": {"ports": [{"devices": [{"device_type": device_type, "slave_id": "234"}]}]}
        }

    async def publish(
        self, topic: str, payload: Optional[str] = None, qos: int = 0, retain: bool = False
    ) -> None:
        await super().publish(topic, payload, qos, retain)
        if topic.startswith(CONFIG_LOAD_TOPIC_PREFIX) and payload is not None:
            reply = json.dumps({"id": json.loads(payload)["id"], "result": self.serial_config})
            self.messages.deliver(aiomqtt.Message(f"{topic}/reply", reply, 0, False, 0, None))


def saved_gateways(config_path: str) -> list:
    with open(config_path, encoding="utf-8") as config_file:
        return json.load(config_file)["gateways"]


class GatewayDeviceTypesTests(unittest.IsolatedAsyncioTestCase):
    async def _get_list(self, device_type: str) -> tuple[list, list]:
        dispatcher = MQTTDispatcher(SerialConfigClient(device_type))
        self.addCleanup(asyncio.create_task(dispatcher.run()).cancel)
        config_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, config_dir)
        config_path = os.path.join(config_dir, "wb-mqtt-dali.conf")
        gateway = Gateway(
            {"gateways": [{"device_id": "wb-dali_234", "buses": [BUS]}]},
            dispatcher,
            config_path,
            MagicMock(),
            load_common_schema(),
            command_registry={},
        )
        return [gw["id"] for gw in await gateway.get_list_rpc_handler({})], saved_gateways(config_path)

    async def test_gateway_templates_keep_configured_gateway(self):
        """The configured gateway wb-dali_234 on any WB-DALI template type stays listed,
        the saved config keeps it with its bus devices."""
        for device_type in ("WB-DALI", "WB-MDALI", "wb-dali-tpl1"):
            with self.subTest(device_type=device_type):
                listed, saved = await self._get_list(device_type)
                self.assertEqual(["wb-dali_234"], listed)
                self.assertEqual(["wb-dali_234"], [gw["device_id"] for gw in saved])
                self.assertEqual(BUS["devices"], saved[0]["buses"][0]["devices"])

    async def test_other_device_type_drops_gateway(self):
        """A wb-mqtt-serial device of another type is not a gateway: the configured one is dropped."""
        self.assertEqual(([], []), await self._get_list("WB-MSW v.4"))
