"""
Verify live camera catalog lookups without a recorder.
"""

import asyncio
from datetime import UTC, datetime

import httpx
import pytest

from app.core.config import HikvisionRecorder
from app.hikvision.hikvision_client import (
    CameraSource,
    HikvisionClient,
    RecorderTransport,
)
from app.hikvision.hikvision_live import LiveCameraCatalog, live_rtsp_source
from app.hikvision.hikvision_models import CameraEvent, EventKind


@pytest.mark.parametrize(
    ("address", "rtsp_host"),
    [
        ("fe80::1%en0", "[fe80::1%25en0]:554"),
        ("fe80::1%12", "[fe80::1%2512]:554"),
        ("fe80::1%25", "[fe80::1%2525]:554"),
        ("https://[2001:db8::1]:8443", "[2001:db8::1]:554"),
        ("recorder.example.invalid", "recorder.example.invalid"),
    ],
)
def test_live_rtsp_source_formats_ipv6_authority(address: str, rtsp_host: str) -> None:
    recorder = HikvisionRecorder(address, "fixture-user")
    url = live_rtsp_source(recorder.address, recorder.username, "fictional@pass", 3)
    assert (
        url
        == f"rtsp://fixture-user:fictional%40pass@{rtsp_host}/Streaming/Channels/302"
    )


@pytest.mark.asyncio
async def test_live_catalog_requests_identity_encoding_and_a_verified_camera(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed: list[str] = []

    async def channels(
        self: RecorderTransport, request: httpx.Request
    ) -> httpx.Response:
        observed.append(request.headers["Accept-Encoding"])
        return httpx.Response(
            200,
            text=(
                "<InputProxyChannelList><InputProxyChannel><id>2</id>"
                "<sourceInputPortDescriptor><srcInputPort>1</srcInputPort>"
                "</sourceInputPortDescriptor></InputProxyChannel></InputProxyChannelList>"
            ),
        )

    monkeypatch.setattr(RecorderTransport, "handle_async_request", channels)
    catalog = LiveCameraCatalog(
        "http://recorder.example.invalid", "operator", "fixture-secret"
    )
    catalog.warm()
    try:
        async with asyncio.timeout(2):
            while not observed:
                await asyncio.sleep(0)
        event = CameraEvent(2, datetime.now(UTC), EventKind.INTRUSION, "Entry")
        assert (observed, catalog.camera_for(event)) == (["identity"], None)
    finally:
        await catalog.stop()


@pytest.mark.asyncio
async def test_live_catalog_wait_reuses_a_completed_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests = 0

    async def channels(
        self: RecorderTransport, request: httpx.Request
    ) -> httpx.Response:
        nonlocal requests
        requests += 1
        if requests == 1:
            return httpx.Response(503)
        return httpx.Response(
            200,
            text=(
                "<InputProxyChannelList><InputProxyChannel><id>2</id>"
                "<name>Entry</name></InputProxyChannel></InputProxyChannelList>"
            ),
        )

    monkeypatch.setattr(RecorderTransport, "handle_async_request", channels)
    catalog = LiveCameraCatalog(
        "http://recorder.example.invalid", "operator", "fixture-secret"
    )
    event = CameraEvent(2, datetime.now(UTC), EventKind.INTRUSION, "Entry")
    try:
        assert await catalog.wait_for_camera(event) is None
        assert await catalog.wait_for_camera(event) is None
        assert requests == 1
        assert catalog.camera_for(event) is None
        camera = await catalog.wait_for_camera(event)
        assert camera is not None and camera.channel == 2
        assert camera.source.name == "Entry"
        assert requests == 2
    finally:
        await catalog.stop()


@pytest.mark.asyncio
async def test_incomplete_live_catalog_uses_one_shared_route_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests = 0
    now = datetime.now(UTC)
    known = CameraEvent(2, now, EventKind.INTRUSION, "Entry")
    discovered = CameraEvent(3, now, EventKind.INTRUSION, "Garage")
    mismatched = CameraEvent(4, now, EventKind.INTRUSION, "Patio")
    entry = CameraSource("fixture-entry", 1, "Entry")
    garage = CameraSource("fixture-garage", 2, "Garage")

    async def sources(self: HikvisionClient) -> dict[int, CameraSource]:
        nonlocal requests
        requests += 1
        if requests == 1:
            return {2: entry}
        return {2: entry, 3: garage, 4: CameraSource("fixture-office", 3, "Office")}

    monkeypatch.setattr(HikvisionClient, "camera_sources", sources)
    catalog = LiveCameraCatalog(
        "http://recorder.example.invalid", "operator", "fixture-secret"
    )
    try:
        assert await catalog.wait_for_camera(known) is not None
        catalog.route_ready()
        assert await catalog.wait_for_camera(known) is not None
        assert requests == 1

        camera, unconfirmed = await asyncio.gather(
            catalog.wait_for_camera(discovered), catalog.wait_for_camera(mismatched)
        )
        assert camera is not None and (camera.channel, camera.source) == (3, garage)
        assert unconfirmed is None
        catalog.route_ready()
        assert await catalog.wait_for_camera(mismatched) is None
        assert requests == 2
    finally:
        await catalog.stop()
