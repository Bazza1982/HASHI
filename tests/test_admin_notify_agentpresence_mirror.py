import asyncio
import base64
import io
import threading
import tempfile
import wave
from pathlib import Path
from types import SimpleNamespace

from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase

from orchestrator import agent_presence_notify
from orchestrator.connector_delivery_preferences import set_connector_preference
from orchestrator.session_store import SessionStore
from orchestrator.workbench_api import WorkbenchApiServer


def _minimal_wav_bytes() -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00" * 1600)
    return buf.getvalue()


class _FakeRuntime:
    def __init__(self, name, global_config, session_store):
        self.name = name
        self.global_config = global_config
        self.session_store = session_store

    def _primary_chat_id(self):
        return 123456


class AdminNotifyAgentPresenceMirrorTest(AioHTTPTestCase):
    """``mirror_agentpresence``: one optional, best-effort companion mirror."""

    async def get_application(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.global_config = SimpleNamespace(
            bridge_home=self.root,
            instance_id="MSI-TEST",
            workbench_port=0,
            admin_token="test-admin-secret",
        )
        self.session_store = SessionStore(self.root / "state" / "sessions.db")
        self.runtime = _FakeRuntime("agent7", self.global_config, self.session_store)
        self.owner = SessionStore.owner_id_for(self.global_config)

        self.captions = []
        self.spoken = []

        def post_json_outcome(path, payload):
            self.captions.append((path, payload))
            return agent_presence_notify.DELIVERY_DELIVERED

        def post_outcome(path, *, data=None, content_type="", caption_id="",
                         caption_producer=""):
            self.spoken.append((path, data, content_type, caption_id))
            return agent_presence_notify.DELIVERY_DELIVERED

        self._original_post_json_outcome = agent_presence_notify._post_json_outcome
        self._original_post_outcome = agent_presence_notify._post_outcome
        agent_presence_notify._post_json_outcome = post_json_outcome
        agent_presence_notify._post_outcome = post_outcome

        server = WorkbenchApiServer.__new__(WorkbenchApiServer)
        server.global_config = self.global_config
        server.session_store = self.session_store
        server.orchestrator = None
        server._check_admin_auth = (
            lambda req: req.headers.get("X-Admin-Token") == "test-admin-secret"
        )
        server._runtime_map = lambda: {"agent7": self.runtime}

        app = web.Application(client_max_size=16 * 1024 * 1024)
        app.router.add_post("/api/admin/notify", server.handle_admin_notify)
        return app

    async def tearDownAsync(self):
        agent_presence_notify._post_json_outcome = self._original_post_json_outcome
        agent_presence_notify._post_outcome = self._original_post_outcome
        await super().tearDownAsync()
        self._tmp.cleanup()

    def _enable_mirror(self, enabled=True):
        set_connector_preference(self.root, self.owner, "agentpresence", "mirror", enabled)

    async def _notify(self, payload):
        return await self.client.post(
            "/api/admin/notify",
            json=payload,
            headers={"X-Admin-Token": "test-admin-secret"},
        )

    def _audio_payload(self, **extra):
        wav = _minimal_wav_bytes()
        payload = {
            "agent": "agent7",
            "text": "语音播报：夜间构建完成。",
            "workbench_only": True,
            "publication_id": "ap-mirror-voice-1",
            "audio": {
                "data_base64": base64.b64encode(wav).decode("ascii"),
                "media_type": "audio/wav",
                "filename": "nightly.wav",
            },
        }
        payload.update(extra)
        return payload

    def _text_payload(self, **extra):
        payload = {
            "agent": "agent7",
            "text": "字幕播报：夜间构建完成。",
            "workbench_only": True,
            "publication_id": "ap-mirror-text-1",
        }
        payload.update(extra)
        return payload

    async def test_the_default_flag_keeps_every_notification_untouched(self):
        self._enable_mirror(True)

        audio = await self._notify(self._audio_payload())
        self.assertEqual(audio.status, 200)
        audio_body = await audio.json()
        self.assertFalse(audio_body["agentpresence_mirrored"])

        text = await self._notify(self._text_payload())
        self.assertEqual(text.status, 200)
        text_body = await text.json()
        self.assertFalse(text_body["agentpresence_mirrored"])

        self.assertEqual(self.captions, [])
        self.assertEqual(self.spoken, [])

    async def test_audio_reaches_the_companion_when_the_owner_enabled_it(self):
        self._enable_mirror(True)

        response = await self._notify(
            self._audio_payload(mirror_agentpresence=True)
        )
        self.assertEqual(response.status, 200)
        body = await response.json()
        self.assertTrue(body["ok"])
        self.assertTrue(body["agentpresence_mirrored"])
        # Workbench delivery still produced its own canonical attachment.
        self.assertTrue(body["attachment_id"])

        self.assertEqual(
            [path for path, _payload in self.captions], ["/v1/captions/project"]
        )
        caption = self.captions[0][1]["caption"]
        self.assertEqual(caption["text"], "语音播报：夜间构建完成。")
        self.assertEqual(caption["source"], "voice")
        self.assertEqual(caption["phase"], "preparing")
        self.assertEqual(caption["target"]["instance_id"], "MSI-TEST")
        self.assertEqual(caption["target"]["agent_id"], "agent7")
        self.assertEqual(caption["target"]["session_id"], body["session_id"])

        self.assertEqual(len(self.spoken), 1)
        path, data, content_type, caption_id = self.spoken[0]
        self.assertEqual(path, "/v1/voice/speak")
        self.assertEqual(content_type, "audio/wav")
        self.assertEqual(data, _minimal_wav_bytes())
        self.assertEqual(caption_id, caption["caption_id"])

    async def test_text_reaches_the_companion_as_a_final_caption(self):
        self._enable_mirror(True)

        response = await self._notify(self._text_payload(mirror_agentpresence=True))
        self.assertEqual(response.status, 200)
        body = await response.json()
        self.assertTrue(body["agentpresence_mirrored"])

        self.assertEqual(len(self.captions), 1)
        caption = self.captions[0][1]["caption"]
        self.assertEqual(caption["text"], "字幕播报：夜间构建完成。")
        self.assertEqual(caption["source"], "text")
        self.assertEqual(caption["phase"], "final")
        self.assertEqual(caption["speaker"], "assistant")
        self.assertEqual(caption["target"]["session_id"], body["session_id"])
        self.assertEqual(self.spoken, [])

    async def test_the_owner_switch_off_keeps_the_delivery_and_reports_false(self):
        self._enable_mirror(False)

        response = await self._notify(self._text_payload(mirror_agentpresence=True))
        self.assertEqual(response.status, 200)
        body = await response.json()
        self.assertTrue(body["ok"])
        self.assertFalse(body["agentpresence_mirrored"])
        self.assertEqual(self.captions, [])
        self.assertEqual(self.spoken, [])

        owner = SessionStore.owner_id_for(self.global_config)
        stored = self.session_store.get_message(
            body["message_id"], session_id=body["session_id"], owner_id=owner
        )
        self.assertIn("字幕播报", stored["content"][0]["text"])

    async def test_an_offline_companion_never_breaks_the_notification(self, ):
        self._enable_mirror(True)

        def offline(*args, **kwargs):
            raise OSError("companion is not running")

        # Exercise the real transport failure handling rather than the stub.
        agent_presence_notify._post_json_outcome = self._original_post_json_outcome
        agent_presence_notify._post_outcome = self._original_post_outcome
        original_urlopen = agent_presence_notify.urllib.request.urlopen
        agent_presence_notify.urllib.request.urlopen = offline
        try:
            response = await self._notify(
                self._audio_payload(mirror_agentpresence=True)
            )
        finally:
            agent_presence_notify.urllib.request.urlopen = original_urlopen

        self.assertEqual(response.status, 200)
        body = await response.json()
        self.assertTrue(body["ok"])
        self.assertFalse(body["agentpresence_mirrored"])
        self.assertTrue(body["attachment_id"])

    async def test_a_hung_companion_never_holds_the_workbench_receipt(self):
        self._enable_mirror(True)
        gate = threading.Event()
        blocked = []

        def hung_post_json(path, payload):
            blocked.append(path)
            gate.wait(10)
            return agent_presence_notify.DELIVERY_DELIVERED

        agent_presence_notify._post_json_outcome = hung_post_json
        try:
            response = await asyncio.wait_for(
                self._notify(self._audio_payload(mirror_agentpresence=True)),
                timeout=5.0,
            )
            body = await response.json()
        finally:
            gate.set()

        # The Workbench delivery is already committed and its receipt no longer
        # waits for the optional mirror, which is still in flight.
        self.assertEqual(response.status, 200)
        self.assertTrue(body["ok"])
        self.assertTrue(body["attachment_id"])
        self.assertIn(body["agentpresence_mirror"]["status"], {"accepted", "processing"})
        self.assertFalse(body["agentpresence_mirrored"])
        self.assertTrue(blocked)
        owner = SessionStore.owner_id_for(self.global_config)
        stored = self.session_store.get_message(
            body["message_id"], session_id=body["session_id"], owner_id=owner
        )
        self.assertIsNotNone(stored)

        # The attempt keeps running and settles once the companion answers.
        settled = await asyncio.to_thread(
            agent_presence_notify.await_mirror_receipt,
            "notice:" + body["message_id"],
            5.0,
        )
        self.assertEqual((settled or {}).get("status"), "delivered")

    async def test_replaying_one_publication_does_not_play_it_twice(self):
        self._enable_mirror(True)
        payload = self._audio_payload(mirror_agentpresence=True)

        first = await self._notify(payload)
        self.assertEqual(first.status, 200)
        first_body = await first.json()
        self.assertTrue(first_body["agentpresence_mirrored"])

        second = await self._notify(payload)
        self.assertEqual(second.status, 200)
        second_body = await second.json()
        self.assertEqual(second_body["message_id"], first_body["message_id"])
        # The replay must not reach the companion a second time.
        self.assertEqual(
            [path for path, _payload in self.captions], ["/v1/captions/project"]
        )
        self.assertEqual(len(self.spoken), 1)
        self.assertEqual(second_body["agentpresence_mirror"]["status"], "delivered")
        self.assertTrue(second_body["agentpresence_mirror"]["deduplicated"])
        self.assertTrue(second_body["agentpresence_mirrored"])

    async def test_a_rejected_caption_with_accepted_speech_is_partial(self):
        self._enable_mirror(True)

        def refuse_caption(path, payload):
            self.captions.append((path, payload))
            return agent_presence_notify.DELIVERY_REFUSED

        agent_presence_notify._post_json_outcome = refuse_caption

        response = await self._notify(self._audio_payload(mirror_agentpresence=True))
        self.assertEqual(response.status, 200)
        body = await response.json()
        self.assertTrue(body["ok"])
        self.assertTrue(body["attachment_id"])
        # A rejected caption with an accepted speech is not a full success.
        self.assertFalse(body["agentpresence_mirrored"])
        receipt = body["agentpresence_mirror"]
        self.assertEqual(receipt["status"], "partial")
        self.assertEqual(receipt["caption"], "failed")
        self.assertEqual(receipt["speech"], "delivered")
        self.assertEqual(len(self.spoken), 1)

    async def test_a_non_boolean_flag_is_rejected_before_anything_is_published(self):
        self._enable_mirror(True)

        response = await self._notify(self._text_payload(mirror_agentpresence="true"))
        self.assertEqual(response.status, 400)
        body = await response.json()
        self.assertFalse(body["ok"])
        self.assertIn("mirror_agentpresence", body["error"])
        self.assertEqual(self.captions, [])
        self.assertEqual(self.spoken, [])

    def test_a_concurrent_replay_starts_only_one_attempt(self):
        """The lookup and the claim of a publication share one critical section."""
        self._enable_mirror(True)
        key = "notice:concurrent-replay"
        barrier = threading.Barrier(2, timeout=5.0)
        widened = []
        original_record = agent_presence_notify._record_mirror

        def widened_record(caption_key, state, **extra):
            if state == agent_presence_notify.MIRROR_ACCEPTED:
                # Widen the registration seam: both replays have already read
                # "unknown" before either registers its attempt.
                widened.append(caption_key)
                try:
                    barrier.wait(2.0)
                except threading.BrokenBarrierError:
                    pass
            return original_record(caption_key, state, **extra)

        receipts = []

        def attempt():
            receipts.append(
                agent_presence_notify.start_mirror_notice(
                    key,
                    self.root,
                    self.owner,
                    instance_id="MSI-TEST",
                    agent_id="agent7",
                    session_id="ses-concurrent",
                    context_generation=0,
                    text="并发重放",
                    caption_id=key,
                    sequence=1,
                    route_revision=1,
                    audio=_minimal_wav_bytes(),
                    mime_type="audio/wav",
                )
            )

        agent_presence_notify._record_mirror = widened_record
        try:
            threads = [threading.Thread(target=attempt) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10.0)
        finally:
            agent_presence_notify._record_mirror = original_record

        settled = agent_presence_notify.await_mirror_receipt(key, 5.0)
        self.assertEqual((settled or {}).get("status"), "delivered")
        self.assertEqual(len(receipts), 2)
        # Exactly one of the two racing replays may claim the publication.
        self.assertTrue(any(receipt.get("deduplicated") for receipt in receipts))
        # One publication, one playback, however the two attempts interleaved.
        self.assertEqual(len(self.spoken), 1)
        self.assertEqual(len(self.captions), 1)

    async def test_a_timed_out_delivery_is_never_replayed(self):
        """The companion may already be playing, so an unknown result is final."""
        self._enable_mirror(True)
        calls = []
        stub_json_outcome = agent_presence_notify._post_json_outcome
        stub_outcome = agent_presence_notify._post_outcome

        def timed_out_json(path, payload):
            calls.append(path)
            return agent_presence_notify.DELIVERY_UNKNOWN

        def timed_out_bytes(path, *, data=None, content_type="", caption_id="",
                            caption_producer=""):
            calls.append(path)
            return agent_presence_notify.DELIVERY_UNKNOWN

        agent_presence_notify._post_json_outcome = timed_out_json
        agent_presence_notify._post_outcome = timed_out_bytes
        try:
            payload = self._audio_payload(mirror_agentpresence=True)
            first = await self._notify(payload)
            first_body = await first.json()
            second = await self._notify(payload)
            second_body = await second.json()
        finally:
            agent_presence_notify._post_json_outcome = stub_json_outcome
            agent_presence_notify._post_outcome = stub_outcome

        self.assertEqual(first.status, 200)
        self.assertTrue(first_body["ok"])
        self.assertTrue(first_body["attachment_id"])
        self.assertFalse(first_body["agentpresence_mirrored"])
        # The companion already holds both payloads; a replay must not re-send.
        self.assertEqual(calls, ["/v1/captions/project", "/v1/voice/speak"])
        # The result never came back, so the attempt is final and unknown.
        self.assertEqual(first_body["agentpresence_mirror"]["status"], "unknown")
        self.assertEqual(first_body["agentpresence_mirror"]["caption"], "unknown")
        self.assertEqual(first_body["agentpresence_mirror"]["speech"], "unknown")
        self.assertEqual(second.status, 200)
        self.assertTrue(second_body["agentpresence_mirror"]["deduplicated"])
        self.assertEqual(second_body["agentpresence_mirror"]["status"], "unknown")

    def test_a_pure_audio_mirror_is_a_full_success(self):
        """A sink this call never asked for cannot demote the attempt."""
        self._enable_mirror(True)

        outcome = agent_presence_notify.mirror_notice(
            self.root,
            self.owner,
            instance_id="MSI-TEST",
            agent_id="agent7",
            session_id="ses-pure-audio",
            context_generation=0,
            text="",
            caption_id="notice:pure-audio",
            sequence=0,
            route_revision=1,
            audio=_minimal_wav_bytes(),
            mime_type="audio/wav",
        )

        self.assertEqual(outcome["status"], "delivered")
        self.assertEqual(outcome["caption"], "not_requested")
        self.assertEqual(outcome["speech"], "delivered")
        self.assertEqual(self.captions, [])
        self.assertEqual(len(self.spoken), 1)

    def test_a_saturated_ledger_never_evicts_an_attempt_still_in_flight(self):
        """The placeholders of attempts still sending survive the ledger limit.

        Evicting one loses the de-duplication record the retry of that
        publication reads, so the retry would send the audio a second time.  A
        new attempt is refused instead, which is safe because nothing was sent.
        """
        self._enable_mirror(True)
        received = threading.Event()
        release = threading.Event()
        calls = []
        saved_ledger = dict(agent_presence_notify._MIRROR_LEDGER)
        original_limit = agent_presence_notify.MIRROR_LEDGER_LIMIT
        stub_json_outcome = agent_presence_notify._post_json_outcome
        stub_outcome = agent_presence_notify._post_outcome

        def delivered_json(path, payload):
            calls.append(path)
            return agent_presence_notify.DELIVERY_DELIVERED

        def blocking_bytes(path, *, data=None, content_type="", caption_id="",
                           caption_producer=""):
            calls.append(path)
            received.set()
            release.wait(10.0)
            return agent_presence_notify.DELIVERY_DELIVERED

        notice = dict(
            instance_id="MSI-TEST",
            agent_id="agent7",
            session_id="ses-ledger-full",
            context_generation=0,
            text="满载",
            sequence=1,
            route_revision=1,
            audio=_minimal_wav_bytes(),
            mime_type="audio/wav",
        )
        agent_presence_notify._post_json_outcome = delivered_json
        agent_presence_notify._post_outcome = blocking_bytes
        agent_presence_notify._MIRROR_LEDGER.clear()
        agent_presence_notify.MIRROR_LEDGER_LIMIT = 1
        try:
            agent_presence_notify.start_mirror_notice(
                "notice:ledger-in-flight",
                self.root,
                self.owner,
                caption_id="notice:ledger-in-flight",
                **notice,
            )
            self.assertTrue(received.wait(5.0))
            # The one slot is busy sending: a new publication must be refused.
            refused = agent_presence_notify.start_mirror_notice(
                "notice:ledger-other",
                self.root,
                self.owner,
                caption_id="notice:ledger-other",
                **notice,
            )
            # And a retry of the in-flight publication stays de-duplicated.
            replay = agent_presence_notify.start_mirror_notice(
                "notice:ledger-in-flight",
                self.root,
                self.owner,
                caption_id="notice:ledger-in-flight",
                **notice,
            )
        finally:
            release.set()
            agent_presence_notify.MIRROR_LEDGER_LIMIT = original_limit
            agent_presence_notify._post_json_outcome = stub_json_outcome
            agent_presence_notify._post_outcome = stub_outcome

        settled = agent_presence_notify.await_mirror_receipt(
            "notice:ledger-in-flight", 5.0
        )
        agent_presence_notify._MIRROR_LEDGER.clear()
        agent_presence_notify._MIRROR_LEDGER.update(saved_ledger)

        # One publication, one caption, one playback: the placeholder survived.
        self.assertTrue(replay.get("deduplicated"))
        self.assertEqual(calls, ["/v1/captions/project", "/v1/voice/speak"])
        self.assertEqual(refused.get("status"), "failed")
        self.assertEqual(refused.get("reason"), "mirror_ledger_full")
        self.assertEqual((settled or {}).get("status"), "delivered")

    def test_a_settled_slot_lets_a_new_publication_through(self):
        """A settled record must be reclaimed so a new publication can start.

        Pruning only ran once the ledger *exceeded* the limit, so a ledger of
        exactly `MIRROR_LEDGER_LIMIT` settled records with nothing in flight
        refused every new publication as `mirror_ledger_full` for good.
        """
        self._enable_mirror(True)
        saved_ledger = dict(agent_presence_notify._MIRROR_LEDGER)
        original_limit = agent_presence_notify.MIRROR_LEDGER_LIMIT
        notice = dict(
            instance_id="MSI-TEST",
            agent_id="agent7",
            session_id="ses-ledger-settled",
            context_generation=0,
            text="\u7ed3\u7b97\u540e\u7684\u65b0\u53d1\u5e03",
            sequence=1,
            route_revision=1,
        )
        agent_presence_notify._MIRROR_LEDGER.clear()
        agent_presence_notify.MIRROR_LEDGER_LIMIT = 1
        try:
            agent_presence_notify.start_mirror_notice(
                "notice:settled-a", self.root, self.owner,
                caption_id="notice:settled-a", **notice,
            )
            first = agent_presence_notify.await_mirror_receipt("notice:settled-a", 5.0)
            # The only slot now holds a settled (delivered) record: nothing is in
            # flight, so the next publication has to be admitted.
            accepted = agent_presence_notify.start_mirror_notice(
                "notice:settled-b", self.root, self.owner,
                caption_id="notice:settled-b", **notice,
            )
            settled = agent_presence_notify.await_mirror_receipt("notice:settled-b", 5.0)
            calls = list(self.captions)
        finally:
            agent_presence_notify.MIRROR_LEDGER_LIMIT = original_limit
            agent_presence_notify._MIRROR_LEDGER.clear()
            agent_presence_notify._MIRROR_LEDGER.update(saved_ledger)

        self.assertEqual((first or {}).get("status"), "delivered")
        self.assertEqual(accepted.get("status"), "accepted")
        self.assertNotIn("deduplicated", accepted)
        self.assertNotEqual(accepted.get("reason"), "mirror_ledger_full")
        self.assertEqual((settled or {}).get("status"), "delivered")
        # Two publications, two captions: the new key really reached the sink.
        self.assertEqual(len(calls), 2)

    def test_a_full_ledger_of_settled_attempts_admits_the_next_publication(self):
        """The reported repro: 256 delivered publications, then one more.

        Every record was settled and nothing was in flight, yet the next
        publication (and its retry) returned `failed / mirror_ledger_full` and no
        new speech was requested at all — a process that lived long enough simply
        stopped mirroring.
        """
        self._enable_mirror(True)
        saved_ledger = dict(agent_presence_notify._MIRROR_LEDGER)
        limit = agent_presence_notify.MIRROR_LEDGER_LIMIT
        agent_presence_notify._MIRROR_LEDGER.clear()
        try:
            for index in range(limit):
                key = "notice:sweep-%03d" % index
                agent_presence_notify.start_mirror_notice(
                    key,
                    self.root,
                    self.owner,
                    caption_id=key,
                    instance_id="MSI-TEST",
                    agent_id="agent7",
                    session_id="ses-sweep",
                    context_generation=0,
                    text="\u7b2c %d \u6761" % index,
                    sequence=index,
                    route_revision=1,
                )
                receipt = agent_presence_notify.await_mirror_receipt(key, 5.0)
                self.assertEqual((receipt or {}).get("status"), "delivered")
            self.assertEqual(len(agent_presence_notify._MIRROR_LEDGER), limit)
            before = len(self.captions)
            fresh = agent_presence_notify.start_mirror_notice(
                "notice:sweep-fresh",
                self.root,
                self.owner,
                caption_id="notice:sweep-fresh",
                instance_id="MSI-TEST",
                agent_id="agent7",
                session_id="ses-sweep",
                context_generation=0,
                text="\u7b2c %d \u6761" % limit,
                sequence=limit,
                route_revision=1,
            )
            settled = agent_presence_notify.await_mirror_receipt("notice:sweep-fresh", 5.0)
            delivered = len(self.captions) - before
        finally:
            agent_presence_notify._MIRROR_LEDGER.clear()
            agent_presence_notify._MIRROR_LEDGER.update(saved_ledger)

        self.assertEqual(fresh.get("status"), "accepted")
        self.assertNotEqual(fresh.get("reason"), "mirror_ledger_full")
        self.assertEqual((settled or {}).get("status"), "delivered")
        self.assertEqual(delivered, 1)

    async def test_a_companion_5xx_is_unknown_not_a_confirmed_refusal(self):
        """A 5xx arrives after the request, so the audio may already be playing."""
        self._enable_mirror(True)
        calls = []
        # The transport classification under test lives in the real functions, so
        # this case runs the production stubs' originals rather than the fakes.
        agent_presence_notify._post_json_outcome = self._original_post_json_outcome
        agent_presence_notify._post_outcome = self._original_post_outcome
        original_urlopen = agent_presence_notify.urllib.request.urlopen

        def gateway_error(request, timeout=None):
            url = getattr(request, "full_url", str(request))
            calls.append(url)
            raise agent_presence_notify.urllib.error.HTTPError(
                url, 502, "Bad Gateway", None, None
            )

        agent_presence_notify.urllib.request.urlopen = gateway_error
        try:
            payload = self._audio_payload(mirror_agentpresence=True)
            first = await self._notify(payload)
            first_body = await first.json()
            second = await self._notify(payload)
            second_body = await second.json()
        finally:
            agent_presence_notify.urllib.request.urlopen = original_urlopen

        self.assertEqual(first.status, 200)
        self.assertTrue(first_body["ok"])
        self.assertTrue(first_body["attachment_id"])
        self.assertFalse(first_body["agentpresence_mirrored"])
        # Received but unconfirmed: final, never replayed.
        self.assertEqual(first_body["agentpresence_mirror"]["status"], "unknown")
        self.assertEqual(first_body["agentpresence_mirror"]["speech"], "unknown")
        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[1].endswith("/v1/voice/speak"))
        self.assertEqual(second.status, 200)
        self.assertTrue(second_body["agentpresence_mirror"]["deduplicated"])
        self.assertEqual(second_body["agentpresence_mirror"]["status"], "unknown")
        self.assertEqual(len(calls), 2)
