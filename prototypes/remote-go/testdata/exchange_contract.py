"""Test-only adapter to the existing Exchange durable inbox/outbox."""
import asyncio
import aiohttp
import json
from pathlib import Path
import runpy
import sys
from types import SimpleNamespace
import time

root = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(root))
fixture = runpy.run_path(str(root / "tests" / "test_exchange_ingress.py"))
from orchestrator.exchange_config import load_exchange_config
from orchestrator.exchange_ingress import ExchangeIngressService
from orchestrator.session_store import SessionStore
from remote.exchange_outbox import ExchangeOutbox
from remote.exchange_protocol import ack_frame, send_frame, utc_timestamp, validate_delivery_frame

from remote.exchange_transport import ExchangeTransport, ExchangeTransportError

state = Path(sys.argv[1])
fixture["_configure"](state)
calls = []


class Runtime:
    startup_success = True

    async def enqueue_api_text(self, text, **_kwargs):
        calls.append(text)
        return "fixture-run"


service = ExchangeIngressService(
    hashi_root=state,
    runtime_map=lambda: {"reviewer": Runtime()},
    session_store=SessionStore(state / "state" / "sessions.sqlite3", instance_id="HASHI2"),
)
outbox_path = state / "state" / "exchange_outbox.sqlite3"
delivery = fixture["_delivery"]()
transport = ExchangeTransport(hashi_root=state, instance_info={"instance_id": "HASHI2"}, workbench_port=18802)
transport._config = load_exchange_config(state)
transport._welcome = {"actor_id": "actor_barry", "instance_address": "server.barry", "epoch": "epoch_slow"}
transport._published_agents = {"reviewer"}
delivery_queue = asyncio.Queue(maxsize=100)


async def receive_wire(raw):
    # The Go fixture passes one frame actually read from TLS WSS. Dispatch and
    # overflow behavior below are the unchanged Python protocol reader.
    class ReceiveStep:
        closed = False
        close_code = None

        async def receive(self):
            self.closed = True
            return SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data=raw)

        async def close(self, *, code):
            self.close_code = code

    step = ReceiveStep()
    try:
        await transport._reader_loop(step, delivery_queue)
    except ExchangeTransportError as error:
        return {"code": error.code, "close_code": step.close_code, "queued": delivery_queue.qsize()}
    return {"queued": delivery_queue.qsize()}


def exchange(request):
    match request["op"]:
        case "delivery":
            attempt = request["attempt"]
            return {**delivery, "delivery_id": f"delivery_{attempt}", "recipient_epoch": f"epoch_{attempt}"}
        case "accept" | "schedule":
            item = validate_delivery_frame(request["delivery"])
            prompt, evidence = fixture["_evidence"](state, item)
            if request["op"] == "accept":
                result = service.accept(evidence=evidence, prompt=prompt)
                return {
                    "key": result.inbox_key, "replayed": result.replayed, "runs": len(calls),
                    "ack": ack_frame(delivery_id=item["delivery_id"], message_id=item["message_id"],
                                     status="delivered"),
                }
            result = asyncio.run(service.schedule(evidence=evidence, prompt=prompt))
            return {"request_id": result.request_id, "runs": len(calls)}
        case "prepare":
            now = time.time()
            outbox = ExchangeOutbox(outbox_path)
            frame = send_frame(
                message_id=request["message_id"], conversation_id="conversation_1", from_agent="reviewer",
                to=delivery["sender"], created_at=utc_timestamp(now), expires_at=utc_timestamp(now + 300),
                message_type="agent_message", in_reply_to=None, text="Synthetic review request.",
            )
            return outbox.put(frame).frame
        case "mark_attempt_lost":
            record = ExchangeOutbox(outbox_path).set_state(request["message_id"], "delivery_unknown")
            return record.state
        case "wire":
            return asyncio.run(receive_wire(request["frame"]))
        case "state":
            record = ExchangeOutbox(outbox_path).get(request["message_id"])
            return None if record is None else {"state": record.state, "updated_at": record.updated_at}
        case "burst":
            return [
                {**delivery, "delivery_id": f"slow_{index}", "message_id": f"message_{index}",
                 "recipient_epoch": "epoch_slow"}
                for index in reversed(range(101))
            ]
        case "drain":
            messages = []
            while not delivery_queue.empty():
                messages.append(delivery_queue.get_nowait()["message_id"])
            return messages
        case "pending":
            return [record.frame for record in ExchangeOutbox(outbox_path).pending()]
        case _:
            raise ValueError("unknown test operation")


for line in sys.stdin:
    print(json.dumps(exchange(json.loads(line)), ensure_ascii=True), flush=True)
