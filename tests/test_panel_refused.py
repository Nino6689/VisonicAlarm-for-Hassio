"""A panel ID the server refuses, and what the account holds instead (#7).

A PowerManage server on REST 15.0 answers a panel login it will not accept
with a 400 naming ``panel_serial`` as ``incorrect``, whatever the cause. The
first report of it came from an account that signed in but could not open
its panel, and the integration could say no more than "unexpected error".

The account's own panel list can be read with the user token alone, at the
very point the login is refused. It tells the causes apart: a different ID
to type, a different server to look on, or neither.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp import web
from homeassistant.config_entries import SOURCE_IMPORT, SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.visonicalarm.api import (
    VisonicApi,
    VisonicAuthError,
    VisonicError,
    VisonicPanelError,
    VisonicResponseError,
    _refuses_panel_serial,
)
from custom_components.visonicalarm.config_flow import _panel_refusal
from custom_components.visonicalarm.const import CONF_PANEL_ID, DOMAIN

from .conftest import ENTRY_DATA, FakeApi
from .test_config_flow import USER_INPUT

# The server's answer, as the first report quoted it.
REFUSAL = (
    '{"error":10001,"error_message":"Bad Request Params",'
    '"error_reason_code":"BadRequestParams",'
    '"extras":[{"key":"panel_serial","value":"incorrect"}]}'
)
# What the panel list holds for each panel, on REST 15.0.
HOUSE = {
    "alias": "House",
    "customization": None,
    "panel_model": "PowerMaster 360R",
    "panel_serial": "DEF456",
    "role": "MASTER_USER",
    "type": "PowerMaster",
}


@pytest.fixture(autouse=True)
def _plain_http():
    """Point the client at http:// so a local stub server can be used."""
    with patch("custom_components.visonicalarm.api.SCHEME", "http"):
        yield


async def _server(
    aiohttp_server,
    *,
    login_status: int = 400,
    login_body: str = REFUSAL,
    panels: Any = None,
    panels_status: int = 200,
):
    """Run a PowerManage server that refuses the panel login."""
    seen: dict[str, Any] = {"panels_headers": None, "panels_calls": 0}

    async def version(_request: web.Request) -> web.Response:
        return web.json_response({"rest_versions": ["15.0"]})

    async def auth(_request: web.Request) -> web.Response:
        return web.json_response({"user_token": "ut"})

    async def panel_login(_request: web.Request) -> web.Response:
        return web.Response(text=login_body, status=login_status, content_type="application/json")

    async def list_panels(request: web.Request) -> web.Response:
        seen["panels_calls"] += 1
        seen["panels_headers"] = dict(request.headers)
        return web.json_response(panels, status=panels_status)

    app = web.Application()
    app.router.add_get("/rest_api/version", version)
    app.router.add_post("/rest_api/15.0/auth", auth)
    app.router.add_post("/rest_api/15.0/panel/login", panel_login)
    app.router.add_get("/rest_api/15.0/panels", list_panels)
    return await aiohttp_server(app), seen


def _client(hass: HomeAssistant, server, panel_id: str = "ABC123") -> VisonicApi:
    return VisonicApi(
        async_get_clientsession(hass),
        f"{server.host}:{server.port}",
        "app",
        "1234",
        "user@example.com",
        "pw",
        panel_id,
    )


class TestWhichRefusalsAreAboutThePanel:
    def test_the_reported_answer_is(self) -> None:
        assert _refuses_panel_serial(VisonicResponseError("no", 400, REFUSAL))

    @pytest.mark.parametrize(
        ("status", "body"),
        [
            # The same words under another status are another matter.
            (500, REFUSAL),
            # A bad user code names the user code.
            (400, '{"extras":[{"key":"user_code","value":"incorrect"}]}'),
            (400, '{"error_message":"Bad Request Params"}'),
            (400, '{"extras":"panel_serial"}'),
            (400, '{"extras":["panel_serial"]}'),
            (400, '["panel_serial"]'),
            (400, "panel_serial incorrect"),
            (400, ""),
        ],
    )
    def test_others_are_not(self, status: int, body: str) -> None:
        assert not _refuses_panel_serial(VisonicResponseError("no", status, body))


class TestTheClientAsksWhatTheAccountHolds:
    async def test_the_accounts_panels_come_with_the_refusal(
        self, hass: HomeAssistant, aiohttp_server, socket_enabled
    ) -> None:
        server, seen = await _server(aiohttp_server, panels=[HOUSE, {"panel_serial": "0A1B2C"}])

        with pytest.raises(VisonicPanelError) as raised:
            await _client(hass, server).async_connect()

        assert raised.value.panel_id == "ABC123"
        assert raised.value.panels == [
            {"serial": "DEF456", "alias": "House"},
            {"serial": "0A1B2C", "alias": ""},
        ]
        assert not raised.value.is_listed
        # Read with the user token alone: there is no session to send.
        assert seen["panels_headers"]["User-Token"] == "ut"
        assert "Session-Token" not in seen["panels_headers"]

    async def test_it_is_still_a_visonic_error_and_not_a_credentials_one(
        self, hass: HomeAssistant, aiohttp_server, socket_enabled
    ) -> None:
        """Whatever already handles a failed connect keeps handling this one.

        And it must not start a reauth: the email and password were accepted.
        """
        server, _seen = await _server(aiohttp_server, panels=[HOUSE])

        with pytest.raises(VisonicError) as raised:
            await _client(hass, server).async_connect()

        assert not isinstance(raised.value, VisonicAuthError)
        assert isinstance(raised.value.__cause__, VisonicResponseError)

    async def test_nobodys_panel_id_goes_into_the_message(
        self, hass: HomeAssistant, aiohttp_server, socket_enabled
    ) -> None:
        """The message is what lands in a log, and logs get pasted into issues."""
        server, _seen = await _server(aiohttp_server, panels=[HOUSE])

        with pytest.raises(VisonicPanelError) as raised:
            await _client(hass, server).async_connect()

        assert "DEF456" not in str(raised.value)
        assert "ABC123" not in str(raised.value)
        assert "number 1" in str(raised.value)

    async def test_an_account_with_no_panels(
        self, hass: HomeAssistant, aiohttp_server, socket_enabled
    ) -> None:
        server, _seen = await _server(aiohttp_server, panels=[])

        with pytest.raises(VisonicPanelError) as raised:
            await _client(hass, server).async_connect()

        assert raised.value.panels == []
        # An empty list was read; that is not the same as no list.
        assert "number 0" in str(raised.value)

    async def test_a_session_that_has_gone_stale_is_not_sent_for_the_list(
        self, hass: HomeAssistant, aiohttp_server, socket_enabled
    ) -> None:
        """A reconnect still holds the old session token while it asks."""
        server, seen = await _server(aiohttp_server, panels=[HOUSE])
        api = _client(hass, server)
        api._session_token = "stale"

        with pytest.raises(VisonicPanelError):
            await api.async_connect()

        assert "Session-Token" not in seen["panels_headers"]

    async def test_a_refused_panel_the_account_does_hold(
        self, hass: HomeAssistant, aiohttp_server, socket_enabled
    ) -> None:
        server, _seen = await _server(aiohttp_server, panels=[HOUSE])

        with pytest.raises(VisonicPanelError) as raised:
            await _client(hass, server, "DEF456").async_connect()

        assert raised.value.is_listed

    @pytest.mark.parametrize(
        ("panels", "status"),
        [
            ({"error": "nope"}, 500),
            ({"panels": [HOUSE]}, 200),
            (None, 200),
            # Entries, but none with a serial: not the same as holding none.
            ([{"alias": "House"}], 200),
            (["junk", {"panel_serial": ""}], 200),
        ],
    )
    async def test_a_list_that_cannot_be_read_is_no_list(
        self, hass: HomeAssistant, aiohttp_server, socket_enabled, panels: Any, status: int
    ) -> None:
        """The refusal is still reported; it just has nothing to add."""
        server, seen = await _server(aiohttp_server, panels=panels, panels_status=status)

        with pytest.raises(VisonicPanelError) as raised:
            await _client(hass, server).async_connect()

        assert raised.value.panels is None
        assert not raised.value.is_listed
        assert "could not be listed" in str(raised.value)
        assert seen["panels_calls"] == 1

    async def test_odd_rows_in_the_list_are_passed_over(
        self, hass: HomeAssistant, aiohttp_server, socket_enabled
    ) -> None:
        server, _seen = await _server(
            aiohttp_server, panels=["x", {"alias": "No serial"}, {"panel_serial": ""}, HOUSE]
        )

        with pytest.raises(VisonicPanelError) as raised:
            await _client(hass, server).async_connect()

        assert raised.value.panels == [{"serial": "DEF456", "alias": "House"}]

    async def test_any_other_refusal_is_left_as_it_was(
        self, hass: HomeAssistant, aiohttp_server, socket_enabled
    ) -> None:
        server, seen = await _server(
            aiohttp_server,
            login_body='{"extras":[{"key":"user_code","value":"incorrect"}]}',
            panels=[HOUSE],
        )

        with pytest.raises(VisonicResponseError) as raised:
            await _client(hass, server).async_connect()

        assert raised.value.status == 400
        assert "user_code" in raised.value.body
        # The list is only asked for when the panel ID is what was refused.
        assert seen["panels_calls"] == 0


class TestWhatThePersonIsTold:
    @pytest.mark.parametrize(
        ("panels", "reason", "listed"),
        [
            ([{"serial": "DEF456", "alias": "House"}], "panel_not_on_account", "DEF456 (House)"),
            (
                [{"serial": "DEF456", "alias": "House"}, {"serial": "0A1B2C", "alias": ""}],
                "panel_not_on_account",
                "DEF456 (House), 0A1B2C",
            ),
            ([], "no_panels", ""),
            (None, "panel_refused", ""),
            # The account holds it and the server refused it all the same.
            ([{"serial": "ABC123", "alias": "House"}], "panel_refused", ""),
        ],
    )
    def test_each_cause_has_its_own_words(
        self, panels: list[dict[str, str]] | None, reason: str, listed: str
    ) -> None:
        assert _panel_refusal(VisonicPanelError("ABC123", panels)) == (
            reason,
            {"panel_id": "ABC123", "panels": listed},
        )

    async def test_setting_up_names_the_panels_and_can_be_tried_again(
        self, hass: HomeAssistant, fake_api: FakeApi, mock_setup_entry: AsyncMock
    ) -> None:
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        refusal = VisonicPanelError("ABC123", [{"serial": "DEF456", "alias": "House"}])

        with patch.object(fake_api, "async_connect", side_effect=refusal):
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], dict(USER_INPUT)
            )

        assert result["type"] is FlowResultType.FORM
        assert result["errors"] == {"base": "panel_not_on_account"}
        assert result["description_placeholders"] == {
            "panel_id": "ABC123",
            "panels": "DEF456 (House)",
        }

        result = await hass.config_entries.flow.async_configure(result["flow_id"], dict(USER_INPUT))
        await hass.async_block_till_done()
        assert result["type"] is FlowResultType.CREATE_ENTRY

    async def test_a_yaml_import_says_the_same(
        self, hass: HomeAssistant, fake_api: FakeApi
    ) -> None:
        with patch.object(fake_api, "async_connect", side_effect=VisonicPanelError("ABC123", [])):
            result = await hass.config_entries.flow.async_init(
                DOMAIN, context={"source": SOURCE_IMPORT}, data=dict(ENTRY_DATA)
            )

        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "no_panels"
        assert result["description_placeholders"] == {"panel_id": "ABC123", "panels": ""}

    async def test_signing_in_again_keeps_the_panels_name_beside_it(
        self, hass: HomeAssistant, fake_api: FakeApi, mock_entry: MockConfigEntry
    ) -> None:
        result = await mock_entry.start_reauth_flow(hass)

        with patch.object(fake_api, "async_connect", side_effect=VisonicPanelError("ABC123", None)):
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], dict(USER_INPUT)
            )

        assert result["errors"] == {"base": "panel_refused"}
        placeholders = result["description_placeholders"]
        assert placeholders["panel_id"] == "ABC123"
        assert placeholders["panels"] == ""
        assert placeholders["panel"] == mock_entry.title

    async def test_changing_the_settings_says_the_same(
        self, hass: HomeAssistant, fake_api: FakeApi, mock_entry: MockConfigEntry
    ) -> None:
        result = await mock_entry.start_reconfigure_flow(hass)
        refusal = VisonicPanelError("ABC123", [{"serial": "DEF456", "alias": ""}])

        with patch.object(fake_api, "async_connect", side_effect=refusal):
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], dict(USER_INPUT)
            )

        assert result["errors"] == {"base": "panel_not_on_account"}
        assert result["description_placeholders"] == {"panel_id": "ABC123", "panels": "DEF456"}

    def test_every_reason_has_words_for_the_form_and_for_the_import(self) -> None:
        import json
        from pathlib import Path

        strings = json.loads(
            (
                Path(__file__).parent.parent / "custom_components/visonicalarm/strings.json"
            ).read_text()
        )["config"]

        for reason in ("panel_not_on_account", "no_panels", "panel_refused"):
            assert reason in strings["error"]
            assert reason in strings["abort"]
        # A placeholder with nothing to fill it shows as raw braces.
        assert "{panels}" not in strings["error"]["no_panels"]
        assert "{panels}" not in strings["error"]["panel_refused"]
        assert "{panels}" in strings["error"]["panel_not_on_account"]


class TestAPanelIdCopiedWithSpacesRoundIt:
    async def test_it_is_stored_and_sent_without_them(
        self, hass: HomeAssistant, fake_api: FakeApi, mock_setup_entry: AsyncMock
    ) -> None:
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})

        with patch(
            "custom_components.visonicalarm.config_flow.VisonicApi", return_value=fake_api
        ) as built:
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], {**USER_INPUT, CONF_PANEL_ID: "  ABC123\t"}
            )
            await hass.async_block_till_done()

        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert result["data"][CONF_PANEL_ID] == "ABC123"
        assert built.call_args.args[-1] == "ABC123"

    async def test_signing_in_again_tidies_it_too(
        self, hass: HomeAssistant, fake_api: FakeApi, mock_entry: MockConfigEntry
    ) -> None:
        result = await mock_entry.start_reauth_flow(hass)

        with patch("custom_components.visonicalarm.async_setup_entry", return_value=True):
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], {**USER_INPUT, CONF_PANEL_ID: " ABC123 "}
            )
            await hass.async_block_till_done()

        assert result["reason"] == "reauth_successful"
        assert mock_entry.data[CONF_PANEL_ID] == "ABC123"

    async def test_a_yaml_panel_id_that_is_a_number_is_left_alone(
        self, hass: HomeAssistant, fake_api: FakeApi, mock_setup_entry: AsyncMock
    ) -> None:
        """YAML reads an all-digit ID as a number; that was always accepted."""
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_IMPORT}, data={**ENTRY_DATA, CONF_PANEL_ID: 123456}
        )

        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert result["data"][CONF_PANEL_ID] == 123456


WRONG_COMBINATION = (
    '{"error":400,"error_message":"Wrong combination","error_reason_code":"WrongCombination"}'
)


class TestWrongEmailOrPassword:
    """#7: ``/auth`` refuses a bad sign-in with a 400, not a 401."""

    async def _client_for(self, hass, aiohttp_server, body: str, status: int = 400) -> VisonicApi:
        async def version(_request: web.Request) -> web.Response:
            return web.json_response({"rest_versions": ["15.0"]})

        async def auth(_request: web.Request) -> web.Response:
            return web.Response(text=body, status=status, content_type="application/json")

        app = web.Application()
        app.router.add_get("/rest_api/version", version)
        app.router.add_post("/rest_api/15.0/auth", auth)
        return _client(hass, await aiohttp_server(app))

    @pytest.mark.parametrize(
        "body",
        [
            WRONG_COMBINATION,
            '{"error_reason_code":"WrongCombination"}',
            '{"error_message":"Wrong combination"}',
            "WrongCombination",
        ],
    )
    async def test_is_a_credentials_error(self, hass, aiohttp_server, socket_enabled, body) -> None:
        api = await self._client_for(hass, aiohttp_server, body)
        with pytest.raises(VisonicAuthError):
            await api.async_connect()

    @pytest.mark.parametrize("body", ['{"error_message":"Bad Request Params"}', ""])
    async def test_another_400_is_not(self, hass, aiohttp_server, socket_enabled, body) -> None:
        api = await self._client_for(hass, aiohttp_server, body)
        with pytest.raises(VisonicResponseError):
            await api.async_connect()

    async def test_a_server_fault_is_not(self, hass, aiohttp_server, socket_enabled) -> None:
        api = await self._client_for(hass, aiohttp_server, WRONG_COMBINATION, status=500)
        with pytest.raises(VisonicResponseError):
            await api.async_connect()
