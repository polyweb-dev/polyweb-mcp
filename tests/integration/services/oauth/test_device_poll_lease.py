"""POLYWEBMCP-76: overlapping device polls must not kill an approved flow.

TLA+ ``ParallelOAuthLifecycle`` found the ordering: poll A takes the device
code to the vendor and is approved, poll B claims the same flow once the
interval passes, the vendor rejects B's reuse of the single-use code with
``invalid_grant``, B ends the flow, and A's token CAS then fails and revokes
the fresh tokens. One poll now holds a lease while it is at the vendor.
"""

import asyncio
from datetime import timedelta

import pytest

from polyweb.models.schema_enums import OAuthGrantStatus
from polyweb.services import credential_oauth
from polyweb.services.parallel_oauth import (
    DeviceAuthorizationPending,
    DeviceCodeExpired,
    DeviceSlowDown,
    ParallelOAuthClient,
)


class _GatedVendor:
    """Hold the first poll at the vendor; any later poll finds the code consumed."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, second_error=DeviceCodeExpired) -> None:
        self.calls = 0
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        original = ParallelOAuthClient.poll_token

        async def poll_token(client, client_id, device_code, client_secret=None):
            self.calls += 1
            if self.calls == 2:
                raise second_error("device grant rejected")
            if self.calls > 2:
                raise DeviceCodeExpired("device grant rejected")
            self.entered.set()
            await self.release.wait()
            return await original(client, client_id, device_code, client_secret)

        monkeypatch.setattr(ParallelOAuthClient, "poll_token", poll_token)


async def test_concurrent_poll_cannot_kill_an_approved_flow(oauth_case, monkeypatch):
    case = oauth_case
    case.stub.poll_script = ["success"]
    vendor = _GatedVendor(monkeypatch)
    start = await case.start()

    first = asyncio.create_task(case.poll())
    await vendor.entered.wait()
    # The next poll is due by pacing alone, but A still holds the device code.
    case.clock[0] += timedelta(seconds=start.interval)
    second = await case.poll()
    assert second.status is OAuthGrantStatus.PENDING
    assert vendor.calls == 1

    vendor.release.set()
    assert (await first).status is OAuthGrantStatus.CONNECTED
    assert (await case.status()).status is OAuthGrantStatus.CONNECTED
    assert case.stub.revoke_calls == 0
    await case.assert_no_leaks()


@pytest.mark.parametrize(
    "second_error", [DeviceCodeExpired, DeviceAuthorizationPending, DeviceSlowDown]
)
async def test_reclaimed_lease_cannot_kill_an_approved_flow(oauth_case, monkeypatch, second_error):
    """The lease lapses while its holder is still redeeming the device code.

    A wall-clock jump, a scheduling pause, or a slow vendor-client teardown can
    outlast the lease even though the holder goes on to receive tokens. The poll
    that reclaims the lapsed lease then gets ``invalid_grant`` for the consumed
    single-use code; reading that as "expired" and ending the flow would make the
    holder's token CAS fail and revoke the tokens the user just approved.
    """

    case = oauth_case
    case.stub.poll_script = ["success"]
    vendor = _GatedVendor(monkeypatch, second_error)
    await case.start()

    first = asyncio.create_task(case.poll())
    await vendor.entered.wait()
    # Past the lease, not merely the interval: the holder's lease has lapsed.
    case.clock[0] += timedelta(seconds=credential_oauth._POLL_LEASE_SECONDS + 1)
    second = await case.poll()
    assert second.status is OAuthGrantStatus.PENDING
    assert vendor.calls == 2

    case.clock[0] += timedelta(seconds=second.interval)
    third = await case.poll()
    assert third.status is OAuthGrantStatus.PENDING
    assert vendor.calls == 3

    vendor.release.set()
    assert (await first).status is OAuthGrantStatus.CONNECTED
    assert (await case.status()).status is OAuthGrantStatus.CONNECTED
    assert case.stub.revoke_calls == 0
    await case.assert_no_leaks()


async def test_lapsed_lease_lets_a_later_poll_reach_the_vendor(oauth_case, monkeypatch):
    case = oauth_case
    case.stub.poll_script = ["authorization_pending", "success"]
    vendor_calls = 0
    original = ParallelOAuthClient.poll_token
    hang = asyncio.Event()

    async def poll_token(client, client_id, device_code, client_secret=None):
        nonlocal vendor_calls
        vendor_calls += 1
        if vendor_calls == 1:
            await hang.wait()  # never set: the holder is stuck at the vendor
        return await original(client, client_id, device_code, client_secret)

    monkeypatch.setattr(ParallelOAuthClient, "poll_token", poll_token)
    await case.start()
    stuck = asyncio.create_task(case.poll())
    while vendor_calls == 0:
        await asyncio.sleep(0)
    case.clock[0] += timedelta(seconds=credential_oauth._POLL_LEASE_SECONDS + 1)
    assert (await case.poll()).status is OAuthGrantStatus.PENDING
    assert vendor_calls == 2
    stuck.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stuck


async def test_vendor_deadline_releases_the_lease(oauth_case, monkeypatch):
    case = oauth_case
    case.stub.poll_script = ["success"]
    monkeypatch.setattr(credential_oauth, "_POLL_VENDOR_DEADLINE_SECONDS", 0.05)
    original = ParallelOAuthClient.poll_token
    vendor_calls = 0

    async def poll_token(client, client_id, device_code, client_secret=None):
        nonlocal vendor_calls
        vendor_calls += 1
        if vendor_calls == 1:
            await asyncio.sleep(3600)
        return await original(client, client_id, device_code, client_secret)

    monkeypatch.setattr(ParallelOAuthClient, "poll_token", poll_token)
    start = await case.start()
    assert (await case.poll()).status is OAuthGrantStatus.PENDING
    # The timed-out poll gave its lease back: the next due poll goes through.
    case.clock[0] += timedelta(seconds=start.interval)
    assert (await case.poll()).status is OAuthGrantStatus.CONNECTED
    assert vendor_calls == 2


async def test_expiry_preserves_live_poll(oauth_case, monkeypatch):
    case = oauth_case
    case.stub.poll_script = ["success"]
    vendor = _GatedVendor(monkeypatch)
    start = await case.start()
    case.clock[0] += timedelta(seconds=start.expires_in - 1)
    first = asyncio.create_task(case.poll())
    await vendor.entered.wait()
    try:
        case.clock[0] += timedelta(seconds=1)
        assert (await case.poll()).status is OAuthGrantStatus.PENDING
        assert vendor.calls == 1
    finally:
        vendor.release.set()
    assert (await first).status is OAuthGrantStatus.CONNECTED
    assert case.stub.revoke_calls == 0


async def test_expiry_without_live_poll_ends_flow(oauth_case):
    start = await oauth_case.start()
    oauth_case.clock[0] += timedelta(seconds=start.expires_in)
    assert (await oauth_case.poll()).status is OAuthGrantStatus.DISCONNECTED
    assert oauth_case.stub.revoke_calls == 0
