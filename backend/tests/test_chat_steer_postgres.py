"""A message that steers, on Postgres: what an entry says of it is asked in
JSON, in the record and in the shadow (``chat_messages._steered``)."""
from __future__ import annotations

from tests.chat_steer_walk import walk
from tests.test_chat_core_words import core_on  # noqa: F401 — fixture used by name
from tests.test_chat_record import flag_on, host_home  # noqa: F401 — fixtures used by name
from tests.test_fs_index_postgres import pytestmark  # noqa: F401  only on the Postgres lane


async def test_one_message_through_all_it_can_go_through(tmp_path, flag_on, core_on):  # noqa: F811
    await walk(tmp_path)
