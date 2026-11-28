"""The capped body read (413) and the shutdown drain. No database."""

from __future__ import annotations

import asyncio

from llm_gateway.api.v1 import body_cap, read_capped
from llm_gateway.main import drain_pending_writes


class FakeRequest:
    """Just enough of a Starlette Request: headers and a chunk stream that counts what was
    actually consumed."""

    def __init__(self, chunks, content_length=None):
        self.headers = {} if content_length is None else {"content-length": str(content_length)}
        self._chunks = chunks
        self.consumed = 0

    async def stream(self):
        for chunk in self._chunks:
            self.consumed += 1
            yield chunk


def read(request, cap):
    return asyncio.run(read_capped(request, cap))


def test_a_body_within_the_cap_is_returned_whole():
    assert read(FakeRequest([b"ab", b"cd"], content_length=4), 4) == b"abcd"
    assert read(FakeRequest([]), 4) == b""


def test_a_body_one_byte_over_the_cap_is_refused():
    assert read(FakeRequest([b"abcde"], content_length=5), 4) is None
    assert read(FakeRequest([b"abc", b"de"]), 4) is None  # no Content-Length: counted as it arrives


def test_a_declared_length_over_the_cap_is_refused_without_reading_anything():
    request = FakeRequest([b"x"] * 1000, content_length=10**9)
    assert read(request, 100) is None
    assert request.consumed == 0


def test_a_lying_content_length_does_not_help():
    request = FakeRequest([b"x" * 10] * 1000, content_length=5)  # claims 5, sends 10,000
    assert read(request, 100) is None
    assert request.consumed == 11  # stopped as soon as the cap was crossed, not after 1000


def test_a_chunked_body_is_cut_off_at_the_cap_without_reading_the_rest():
    request = FakeRequest([b"x" * 1024] * 10_000)
    assert read(request, 4096) is None
    assert request.consumed == 5  # 5 KiB seen; the other 9,995 chunks were never pulled


def test_a_junk_content_length_is_only_a_hint():
    assert read(FakeRequest([b"abc"], content_length="not-a-number"), 4) == b"abc"
    assert read(FakeRequest([b"abc"], content_length="-5"), 4) == b"abc"


def test_the_cap_covers_the_worst_case_json_escaping_plus_the_other_fields():
    # One input byte can become six body bytes ("\u0000"), so 4000 bytes may need 24000.
    assert body_cap(4000) >= 6 * 4000 + 10_000


def test_drain_waits_for_writes_but_gives_up_after_its_bound():
    async def scenario():
        quick, slow = asyncio.create_task(asyncio.sleep(0.01)), asyncio.create_task(asyncio.sleep(30))
        pending = {quick, slow}
        started = asyncio.get_running_loop().time()
        await drain_pending_writes(pending, 0.2)
        assert quick.done() and not slow.done()  # bounded: it did not wait 30 s
        assert asyncio.get_running_loop().time() - started < 2
        slow.cancel()

    asyncio.run(scenario())
    asyncio.run(drain_pending_writes(set(), 1))  # nothing pending: returns at once
