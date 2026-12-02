from __future__ import annotations

import json
import types
from pathlib import Path

import pytest
from aiohttp.test_utils import make_mocked_request

from orchestrator.roster_groups import RosterGroupError, RosterGroupStore
from orchestrator.workbench_api import WorkbenchApiServer


def _payload(revision=0, groups=None, ungrouped=None):
    return {
        "expected_revision": revision,
        "groups": groups if groups is not None else [],
        "ungrouped_members": ungrouped if ungrouped is not None else [],
    }


def _store(tmp_path: Path, agents=("yun", "may", "kqs")) -> RosterGroupStore:
    return RosterGroupStore(
        state_dir=tmp_path / "state",
        known_agents=lambda: list(agents),
    )


# â”€â”€ store behaviour â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€


def test_empty_store_reads_as_revision_zero_and_writes_nothing(tmp_path):
    store = _store(tmp_path)
    assert store.read() == {
        "schema_version": 1, "revision": 0, "groups": [], "ungrouped_members": [],
        "member_identities": {},
    }
    assert not (tmp_path / "state" / "roster_groups.json").exists()


def test_replace_persists_order_and_bumps_revision(tmp_path):
    store = _store(tmp_path)
    groups = [
        {"id": "g2", "name": "Research", "members": ["may", "yun"]},
        {"id": "g1", "name": "Ops", "members": ["kqs"]},
    ]
    saved = store.replace(_payload(0, groups, []))
    assert saved["revision"] == 1
    assert [g["id"] for g in saved["groups"]] == ["g2", "g1"]
    assert saved["groups"][0]["members"] == ["may", "yun"]

    reopened = RosterGroupStore(state_dir=tmp_path / "state")
    assert reopened.read() == saved


def test_stale_revision_is_refused_with_the_current_one(tmp_path):
    store = _store(tmp_path)
    store.replace(_payload(0, [{"id": "g", "name": "A", "members": []}]))
    with pytest.raises(RosterGroupError) as caught:
        store.replace(_payload(0, [{"id": "g", "name": "B", "members": []}]))
    assert caught.value.code == "roster_revision_conflict"
    assert caught.value.status == 409
    assert caught.value.details["revision"] == 1
    assert store.read()["groups"][0]["name"] == "A"


def test_unknown_member_refused_and_document_untouched(tmp_path):
    store = _store(tmp_path)
    store.replace(_payload(0, [{"id": "g", "name": "A", "members": ["yun"]}]))
    with pytest.raises(RosterGroupError) as caught:
        store.replace(
            _payload(1, [{"id": "g", "name": "A", "members": ["yun", "ghost"]}])
        )
    assert caught.value.code == "roster_unknown_member"
    assert caught.value.details["unknown_members"] == ["ghost"]
    assert store.read()["revision"] == 1
    assert store.read()["groups"][0]["members"] == ["yun"]
    # No half-written temporary file survives a refused write.
    assert list((tmp_path / "state").glob("*.tmp")) == []


def test_member_may_not_appear_twice(tmp_path):
    store = _store(tmp_path)
    with pytest.raises(RosterGroupError) as caught:
        store.replace(_payload(
            0,
            [{"id": "a", "name": "A", "members": ["yun"]}],
            ["yun"],
        ))
    assert caught.value.code == "roster_duplicate_member"


def test_group_ids_are_unique_and_reserved_name_is_refused(tmp_path):
    store = _store(tmp_path)
    with pytest.raises(RosterGroupError) as duplicate:
        store.replace(_payload(0, [
            {"id": "a", "name": "A", "members": []},
            {"id": "a", "name": "B", "members": []},
        ]))
    assert duplicate.value.code == "roster_duplicate_group"
    with pytest.raises(RosterGroupError) as reserved:
        store.replace(_payload(0, [{"id": "__ungrouped__", "name": "A", "members": []}]))
    assert reserved.value.code == "roster_duplicate_group"


def test_names_and_documents_are_validated(tmp_path):
    store = _store(tmp_path)
    with pytest.raises(RosterGroupError) as empty_name:
        store.replace(_payload(0, [{"id": "a", "name": "   ", "members": []}]))
    assert empty_name.value.code == "roster_invalid_name"
    with pytest.raises(RosterGroupError) as long_name:
        store.replace(_payload(0, [{"id": "a", "name": "x" * 81, "members": []}]))
    assert long_name.value.code == "roster_invalid_name"
    with pytest.raises(RosterGroupError) as extra:
        store.replace({**_payload(0), "owner": "someone"})
    assert extra.value.code == "roster_invalid"
    with pytest.raises(RosterGroupError) as bad_revision:
        store.replace({"groups": [], "ungrouped_members": []})
    assert bad_revision.value.code == "roster_invalid_revision"


def test_corrupt_document_is_reported_not_repaired(tmp_path):
    path = tmp_path / "state" / "roster_groups.json"
    path.parent.mkdir(parents=True)
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(RosterGroupError) as caught:
        _store(tmp_path).read()
    assert caught.value.code == "roster_storage_unavailable"
    assert caught.value.status == 503


def test_unicode_names_round_trip(tmp_path):
    store = _store(tmp_path)
    saved = store.replace(_payload(0, [{"id": "g", "name": "ç ”ç©¶ç»„", "members": ["yun"]}]))
    raw = (tmp_path / "state" / "roster_groups.json").read_text(encoding="utf-8")
    assert "ç ”ç©¶ç»„" in raw
    assert store.read() == saved


# â”€â”€ HTTP handlers â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€


class _StubApi:
    """Just enough of WorkbenchApiServer for the two handlers."""

    def __init__(self, root: Path, agents=("yun", "may")):
        self.config_path = root / "agents.json"
        self.config_path.write_text("{}", encoding="utf-8")
        self._agents = list(agents)
        self._runtime_list = lambda: [
            types.SimpleNamespace(name=name) for name in self._agents
        ]
        self._v1_owner_id = lambda request: "owner"
        self._check_admin_auth = lambda request: True

    _roster_group_store = WorkbenchApiServer._roster_group_store
    _roster_group_failure = staticmethod(WorkbenchApiServer._roster_group_failure)
    _v1_error = staticmethod(WorkbenchApiServer._v1_error)
    handle_v1_roster_groups_get = WorkbenchApiServer.handle_v1_roster_groups_get
    handle_v1_roster_groups_put = WorkbenchApiServer.handle_v1_roster_groups_put


def _json_request(method, payload, path="/api/v1/roster/groups"):

    async def read():
        return payload

    request = make_mocked_request(method, path)
    request.json = read  # type: ignore[method-assign]
    return request


async def _body(response):
    return json.loads(response.body.decode("utf-8"))


@pytest.mark.asyncio
async def test_handlers_read_and_write_groups(tmp_path):
    stub = _StubApi(tmp_path)
    get_response = await _StubApi.handle_v1_roster_groups_get(
        stub, make_mocked_request("GET", "/api/v1/roster/groups")
    )
    assert get_response.status == 200
    assert await _body(get_response) == {
        "ok": True, "schema_version": 1, "revision": 0, "groups": [], "ungrouped_members": [],
        "member_identities": {}, "can_write": True,
    }

    put_response = await _StubApi.handle_v1_roster_groups_put(
        stub,
        _json_request("PUT", _payload(
            0, [{"id": "g", "name": "Research", "members": ["yun"]}], ["may"],
        )),
    )
    assert put_response.status == 200
    body = await _body(put_response)
    assert body["ok"] is True and body["revision"] == 1
    assert body["groups"][0]["members"] == ["yun"]
    assert body["ungrouped_members"] == ["may"]

    again = await _StubApi.handle_v1_roster_groups_get(
        stub, make_mocked_request("GET", "/api/v1/roster/groups")
    )
    assert (await _body(again))["revision"] == 1


@pytest.mark.asyncio
async def test_handlers_keep_stable_error_codes(tmp_path):
    stub = _StubApi(tmp_path)
    await _StubApi.handle_v1_roster_groups_put(
        stub, _json_request("PUT", _payload(0, [{"id": "g", "name": "A", "members": []}]))
    )
    conflict = await _StubApi.handle_v1_roster_groups_put(
        stub, _json_request("PUT", _payload(0, [{"id": "g", "name": "B", "members": []}]))
    )
    assert conflict.status == 409
    assert (await _body(conflict))["error_code"] == "roster_revision_conflict"

    unknown = await _StubApi.handle_v1_roster_groups_put(
        stub, _json_request("PUT", _payload(1, [{"id": "g", "name": "A", "members": ["ghost"]}]))
    )
    assert unknown.status == 400
    payload = await _body(unknown)
    assert payload["error_code"] == "roster_unknown_member"
    assert payload["unknown_members"] == ["ghost"]


# ── member identities ────────────────────────────────────────────────────────


def test_identities_persist_next_to_the_names(tmp_path):
    store = _store(tmp_path)
    groups = [{"id": "g", "name": "Research", "members": ["yun", "may"]}]
    saved = store.replace({
        **_payload(0, groups, []),
        "member_identities": {"yun": "@lifecycle/" + "a" * 32},
    })
    assert saved["member_identities"] == {"yun": "@lifecycle/" + "a" * 32}
    # Names stay exactly what the document says; the identity rides beside them.
    assert saved["groups"][0]["members"] == ["yun", "may"]

    reopened = RosterGroupStore(state_dir=tmp_path / "state")
    assert reopened.read()["member_identities"] == {"yun": "@lifecycle/" + "a" * 32}


def test_a_writer_that_does_not_know_identities_does_not_erase_them(tmp_path):
    store = _store(tmp_path)
    identity = "@lifecycle/" + "a" * 32
    store.replace({
        **_payload(0, [{"id": "g", "name": "Research", "members": ["yun"]}], []),
        "member_identities": {"yun": identity},
    })
    # An older client sends the documented shape only.
    after = store.replace(_payload(1, [{"id": "g", "name": "Renamed", "members": ["yun"]}], []))
    assert after["member_identities"] == {"yun": identity}


def test_an_explicit_identity_replaces_the_stored_one(tmp_path):
    store = _store(tmp_path)
    old = "@lifecycle/" + "a" * 32
    new = "@lifecycle/" + "b" * 32
    store.replace({
        **_payload(0, [{"id": "g", "name": "Research", "members": ["yun"]}], []),
        "member_identities": {"yun": old},
    })
    after = store.replace({
        **_payload(1, [{"id": "g", "name": "Research", "members": ["yun"]}], []),
        "member_identities": {"yun": new},
    })
    assert after["member_identities"] == {"yun": new}
    # An explicit empty value clears it back to a bare name.
    cleared = store.replace({
        **_payload(2, [{"id": "g", "name": "Research", "members": ["yun"]}], []),
        "member_identities": {"yun": ""},
    })
    assert cleared["member_identities"] == {}


def test_an_identity_for_a_member_that_is_not_here_is_refused(tmp_path):
    store = _store(tmp_path)
    with pytest.raises(RosterGroupError) as caught:
        store.replace({
            **_payload(0, [{"id": "g", "name": "Research", "members": ["yun"]}], []),
            "member_identities": {"may": "@lifecycle/" + "b" * 32},
        })
    assert caught.value.code == "roster_invalid_member"
    # Refused means nothing written.
    assert store.read()["revision"] == 0


def test_a_document_without_the_field_reads_as_no_identities(tmp_path):
    path = tmp_path / "state" / "roster_groups.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({
        "schema_version": 1, "revision": 4,
        "groups": [{"id": "g", "name": "Research", "members": ["yun"]}],
        "ungrouped_members": [],
    }), encoding="utf-8")
    document = RosterGroupStore(state_dir=tmp_path / "state").read()
    assert document["revision"] == 4
    assert document["member_identities"] == {}


@pytest.mark.asyncio
async def test_handlers_require_an_owner(tmp_path):
    stub = _StubApi(tmp_path)
    stub._v1_owner_id = lambda request: None
    response = await _StubApi.handle_v1_roster_groups_get(
        stub, make_mocked_request("GET", "/api/v1/roster/groups")
    )
    assert response.status == 401


@pytest.mark.asyncio
async def test_writes_require_an_instance_administrator(tmp_path):
    """A caller without the instance administrator credential may read, not write."""

    stub = _StubApi(tmp_path)
    stub._check_admin_auth = lambda request: False

    get_response = await _StubApi.handle_v1_roster_groups_get(
        stub, make_mocked_request("GET", "/api/v1/roster/groups")
    )
    assert get_response.status == 200
    assert (await _body(get_response))["can_write"] is False

    refused = await _StubApi.handle_v1_roster_groups_put(
        stub,
        _json_request("PUT", _payload(0, [{"id": "g", "name": "Research", "members": ["yun"]}])),
    )
    assert refused.status == 403
    assert (await _body(refused))["error_code"] == "roster_admin_required"

    # Nothing was written: the revision is still 0 and the groups are still empty.
    after = await _StubApi.handle_v1_roster_groups_get(
        stub, make_mocked_request("GET", "/api/v1/roster/groups")
    )
    body = await _body(after)
    assert body["revision"] == 0
    assert body["groups"] == []
# HASHI-Fingerprint: hfp_bf66a6acad474b9c9c0146e6c9af1c1d
