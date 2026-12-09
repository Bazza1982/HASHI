"""Test-only adapter to the existing Exchange durable inbox/outbox."""
import asyncio
import json
from pathlib import Path
import runpy
import sys
import time

root = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(root))
fixture = runpy.run_path(str(root / "tests" / "test_exchange_ingress.py"))
from orchestrator.exchange_ingress import ExchangeIngressService
from orchestrator.session_store import SessionStore
from remote.exchange_outbox import ExchangeOutbox
from remote.exchange_protocol import ack_frame, send_frame, utc_timestamp, validate_delivery_frame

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
                message_id="outbox_1", conversation_id="conversation_1", from_agent="reviewer",
                to=delivery["sender"], created_at=utc_timestamp(now), expires_at=utc_timestamp(now + 300),
                message_type="agent_message", in_reply_to=None, text="Synthetic review request.",
            )
            return outbox.put(frame).frame
        case "update_outbox":
            record = ExchangeOutbox(outbox_path).set_state("outbox_1", request["state"])
            return record.state
        case "pending":
            return [record.frame for record in ExchangeOutbox(outbox_path).pending()]
        case _:
            raise ValueError("unknown test operation")


for line in sys.stdin:
    print(json.dumps(exchange(json.loads(line)), ensure_ascii=True), flush=True)
