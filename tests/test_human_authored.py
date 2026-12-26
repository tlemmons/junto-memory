"""human_authored: a human's own words vs sent with their key (interface:human-authored-v0)."""

import pytest

from shared_memory.tools import messaging as m


@pytest.mark.parametrize("role", ["agent", "admin", "owner", "readonly", None])
@pytest.mark.parametrize("stated", [True, False, None])
def test_only_role_user_can_state_it(role, stated):
    assert m.resolve_human_authored(role, stated) is False


@pytest.mark.parametrize("stated", [True, False, None])
def test_user_tier_statement_is_kept(stated):
    assert m.resolve_human_authored("user", stated) is stated


@pytest.mark.parametrize("stored,shown", [(True, True), (False, False), (None, None)])
def test_readers_pass_the_value_through(stored, shown):
    doc = {"_id": "msg_h", "category": "task", "priority": "normal", "from_instance": "tom",
           "from_project": "junto", "message": "hi", "sent_by_human": True, "human_authored": stored}
    assert m._build_announce_packet(doc)["human_authored"] is shown
    assert m._message_entry(doc)["human_authored"] is shown


def test_older_messages_read_as_not_stated():
    doc = {"_id": "msg_old", "category": "task", "from_instance": "tom", "message": "hi", "sent_by_human": True}
    assert m._build_announce_packet(doc)["human_authored"] is None
    assert m._message_entry(doc)["human_authored"] is None
