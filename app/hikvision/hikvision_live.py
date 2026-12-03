"""
Bind live-view links to recorder camera identities.
"""

import asyncio
from dataclasses import dataclass, field
from enum import Enum, auto
from urllib.parse import quote, urlsplit

import httpx

from app.hikvision.hikvision_client import (
    CameraAvailability,
    CameraSource,
    HikvisionClient,
    HikvisionError,
    RecorderAuth,
    RecorderTransport,
)
from app.hikvision.hikvision_models import CameraEvent

_RTSP_PORT = 554
_SUBSTREAM_SUFFIX = "02"


class LiveStatus(Enum):
    """
    Indicate why a live session could not be opened.
    """

    BUSY = auto()
    UNAVAILABLE = auto()


@dataclass(frozen=True, slots=True)
class LiveCamera:
    """
    Identify the recorder input and the camera details known at link creation.
    """

    channel: int
    source: CameraSource = field(repr=False)


@dataclass(frozen=True, slots=True)
class LiveCameraSelection:
    """
    Bind an on-demand link to a channel and its unique recorder name.
    """

    channel: int
    name: str


class LiveCameraCatalog:
    """
    Bind live links to recorder inputs and recheck their identity before playback.
    """

    def __init__(self, address: str, username: str, password: str) -> None:
        self._address = address
        self._username = username
        self._password = password
        self._catalog: asyncio.Task[dict[int, CameraSource] | None] | None = None
        self._catalog_before_route: (
            asyncio.Task[dict[int, CameraSource] | None] | None
        ) = None
        self._retry_on_failure = False
        self._request_is_route_retry = False
        self._sources: dict[int, CameraSource] = {}

    def warm(self) -> None:
        """
        Refresh the known camera list in the background.
        """
        self._request()

    def route_ready(self, *, new_alert: bool = False) -> None:
        """
        Allow a shared refresh for failed or incomplete results at route readiness.

        :param new_alert: Allow a refresh for a new alert after an earlier route retry.
        """
        request = self._catalog
        if (
            request is None
            or request.cancelled()
            or (self._request_is_route_retry and not new_alert)
        ):
            return
        if not request.done():
            self._catalog_before_route = request
            self._retry_on_failure = True
        elif request.exception() is not None or request.result() is None:
            self._request(route_retry=True)
        else:
            self._catalog_before_route = request

    async def stop(self) -> None:
        """
        Cancel the last catalog request and forget known cameras.
        """
        if self._catalog is not None:
            self._catalog.cancel()
            await asyncio.gather(self._catalog, return_exceptions=True)
        self._catalog = None
        self._catalog_before_route = None
        self._retry_on_failure = False
        self._request_is_route_retry = False
        self._sources.clear()

    def camera_for(self, event: CameraEvent) -> LiveCamera | None:
        """
        Find the known input for an alert without waiting for a catalog request.

        :param event: Opening event from the recorder's alert stream.
        :return: The matching camera binding, if known.
        """
        camera = self._bind(event)
        if camera is None:
            self.warm()
        return camera

    async def wait_for_camera(self, event: CameraEvent) -> LiveCamera | None:
        """
        Resolve an alert's camera using the catalog and any shared route refresh.

        :param event: Opening event from the recorder's alert stream.
        :return: The matching camera binding, if available.
        """
        camera = self._bind(event)
        if camera is not None:
            return camera
        request = self._catalog if self._catalog is not None else self._request()
        sources = await asyncio.shield(request)
        if sources is None:
            return None
        camera = self._bind(event)
        if camera is not None or request is not self._catalog_before_route:
            return camera
        # Other alerts may already have started or completed the shared refresh.
        latest = self._catalog
        if latest is request:
            latest = self._request(route_retry=True)
        if latest is None:
            return None
        sources = await asyncio.shield(latest)
        return self._bind(event) if sources is not None else None

    def _bind(self, event: CameraEvent) -> LiveCamera | None:
        source = self._sources.get(event.channel_id)
        if source is None or (
            event.channel_name is not None
            and (
                source.name is None
                or event.channel_name.casefold() != source.name.casefold()
            )
        ):
            return None
        if source.serial is None and source.name is None:
            return None
        return LiveCamera(event.channel_id, source)

    async def confirm(self, camera: LiveCamera) -> LiveCamera | None:
        """
        Verify that a fresh recorder catalog still matches a live link.

        :param camera: Binding captured when the link was created.
        :return: The refreshed binding if it still matches.
        """
        sources = await asyncio.shield(self._request())
        current = sources.get(camera.channel) if sources is not None else None
        if current is not None and same_live_camera(camera.source, current):
            return LiveCamera(camera.channel, current)
        return None

    async def camera_availability(self) -> CameraAvailability:
        """
        Read current recorder availability without updating alert bindings.

        :return: Fresh named cameras and channel statuses.
        :raises HikvisionError: If recorder availability cannot be read.
        """
        try:
            async with self._recorder_session() as http:
                return await HikvisionClient(http).camera_availability()
        except OSError, NotImplementedError:
            raise HikvisionError(
                "Unable to read recorder camera availability."
            ) from None

    def _recorder_session(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self._address,
            auth=RecorderAuth(self._username, self._password),
            transport=RecorderTransport(trust_env=False),
            trust_env=False,
            headers={"Accept-Encoding": "identity"},
        )

    def _request(
        self, *, route_retry: bool = False
    ) -> asyncio.Task[dict[int, CameraSource] | None]:
        if self._catalog is None or self._catalog.done():
            self._retry_on_failure = False
            self._request_is_route_retry = route_retry
            self._catalog = asyncio.create_task(self._refresh())
        return self._catalog

    async def _refresh(self) -> dict[int, CameraSource] | None:
        sources = await self._read_sources()
        if sources is None and self._retry_on_failure:
            self._retry_on_failure = False
            self._request_is_route_retry = True
            self._catalog_before_route = None
            return await self._read_sources()
        return sources

    async def _read_sources(self) -> dict[int, CameraSource] | None:
        try:
            async with self._recorder_session() as http:
                sources = await HikvisionClient(http).camera_sources()
        except HikvisionError, OSError, NotImplementedError:
            return None
        self._sources = sources
        return sources


def live_rtsp_source(address: str, username: str, password: str, channel: int) -> str:
    """
    Build the authenticated private URL for a recorder substream.

    :param address: Configured HTTP origin of the recorder.
    :param username: Recorder username.
    :param password: Recorder password.
    :param channel: Input to read.
    :return: The RTSP URL, suitable only for private input to the bridge.
    """
    host = urlsplit(address).hostname or ""
    if ":" in host:
        # Escape the raw zone separator and supply the port explicitly for go2rtc.
        host = host.replace("%", "%25", 1)
        host = f"[{host}]:{_RTSP_PORT}"
    user = quote(username, safe="")
    secret = quote(password, safe="")
    return (
        f"rtsp://{user}:{secret}@{host}/Streaming/Channels/{channel}{_SUBSTREAM_SUFFIX}"
    )


def same_live_camera(expected: CameraSource, current: CameraSource) -> bool:
    """
    Check whether a recorder input still matches a known camera binding.

    :param expected: Camera identity in the link.
    :param current: Latest camera identity.
    :return: Whether the camera can be treated as the same input.
    """
    if expected.serial is None and expected.name is None:
        return False
    if expected.serial is not None and expected.port is not None:
        return (expected.serial, expected.port) == (current.serial, current.port)
    return (
        (expected.serial is None or expected.serial == current.serial)
        and (expected.port is None or expected.port == current.port)
        and (
            expected.name is None
            or (
                current.name is not None
                and expected.name.casefold() == current.name.casefold()
            )
        )
    )
