import asyncio
from unittest.mock import Mock, call

import paho.mqtt.client as paho
import pytest

from mango import Agent, create_mqtt_container


@pytest.mark.asyncio
@pytest.mark.parametrize("inbox_topic", ["inbox", None])
async def test_reconnect_restores_active_subscriptions(inbox_topic):
    container = create_mqtt_container(broker_addr="localhost", client_id="inbox")
    container.inbox_topic = inbox_topic
    container._loop = asyncio.get_running_loop()
    client = container.mqtt_client = Mock(spec=paho.Client)
    container._set_mqtt_callbacks()

    def subscribe(topic, qos):
        mid = client.subscribe.call_count
        client.on_subscribe(client, None, mid, [qos], None)
        return paho.MQTT_ERR_SUCCESS, mid

    client.subscribe.side_effect = subscribe
    first = container.register(Agent())
    second = container.register(Agent())
    await container.subscribe_for_agent(aid=first.aid, topic="sensor/+", qos=1)
    await container.subscribe_for_agent(aid=second.aid, topic="sensor/+", qos=2)
    await container.subscribe_for_agent(aid=second.aid, topic="events", qos=0)
    await container.subscribe_for_agent(aid=first.aid, topic="old")
    container.deregister(first.aid)
    client.subscribe.reset_mock()

    await asyncio.to_thread(client.on_connect, client, None, {}, 0, None)

    expected = [call("sensor/+", qos=1), call("events", qos=0)]
    if inbox_topic is not None:
        expected.append(call(inbox_topic, qos=2))
    assert client.subscribe.call_count == len(expected)
    client.subscribe.assert_has_calls(expected, any_order=True)


@pytest.mark.asyncio
async def test_failed_subscription_can_be_retried():
    container = create_mqtt_container(broker_addr="localhost", client_id="inbox")
    client = container.mqtt_client = Mock(spec=paho.Client)
    client.subscribe.return_value = (paho.MQTT_ERR_NO_CONN, None)
    agent = container.register(Agent())

    assert not await container.subscribe_for_agent(aid=agent.aid, topic="events")
    assert not await container.subscribe_for_agent(aid=agent.aid, topic="events")
    assert client.subscribe.call_count == 2
