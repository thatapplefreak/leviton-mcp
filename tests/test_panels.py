"""Panels, circuits and draw, through the `list_panels` and `current_draw` tools."""

from .cloud import BARN_HUB, HOUSE_HUB, breaker
from .conftest import code_of, data, error

TWO_POLE_NOTE = (
    "A two-pole circuit: watts is the sum of the two legs as reported. Whether that is the "
    "circuit's full draw is not confirmed."
)
HEAT_PUMP = {
    "panel": "House Panel",
    "name": "Heat Pump",
    "watts": 3000,  # both legs
    "legs_watts": [1510, 1490],
    "watts_note": TWO_POLE_NOTE,
}
FRESHNESS = (
    "As recent as each panel's last reported change. The cloud gives no time for that "
    "change, and a draw that has not changed may not have been reported for a while."
)


async def test_list_panels_shows_circuits_by_position_and_which_are_metered(client):
    result = await data(client, "list_panels")
    house, barn = result["panels"]
    assert (house["name"], house["online"], house["measures_whole_home"]) == (
        "House Panel",
        True,
        True,
    )
    # Metered circuits also show their state and what can be switched (step 4).
    switchable = {"state": "on", "handle": "on", "remote": "on", "can_switch": "off"}
    assert house["circuits"] == [
        {"name": "Heat Pump", "position": 1, "poles": 2, "rated_amps": 30, "metered": True,
         **switchable},
        {"name": "Water Heater", "position": 3, "poles": 1, "rated_amps": 20, "metered": True,
         **switchable},
        {"name": "Dryer", "position": 5, "poles": 2, "rated_amps": 30, "metered": False},
        {"name": "Position 7", "position": 7, "poles": 1, "rated_amps": 15, "metered": False},
    ]  # fmt: skip
    assert barn["name"] == "Barn Panel" and barn["measures_whole_home"] is False
    assert "not metered have no figures" in result["note"]


async def test_unnamed_panels_get_numbered_names(cloud, client):
    for hub in cloud.hubs:
        hub["name"] = ""
    result = await data(client, "list_panels")
    assert [p["name"] for p in result["panels"]] == ["Panel 1", "Panel 2"]


async def test_a_home_without_panels_has_no_data(cloud, client):
    cloud.hubs = []
    for tool in ("list_panels", "current_draw"):
        assert code_of(await error(client, tool)) == "NO_DATA"
    assert code_of(await error(client, "usage", view="day", panel="House Panel")) == "NO_DATA"


async def test_current_draw_for_the_whole_home(client):
    result = await data(client, "current_draw")
    assert result["whole_home"] == {"watts": 2031}  # 1200.4 + 830.3, from the grid measurement
    assert result["circuits"] == [
        HEAT_PUMP,
        {"panel": "Barn Panel", "name": "Well Pump", "watts": 640},  # missing leg counts as 0
        {"panel": "House Panel", "name": "Water Heater", "watts": 4},
    ]
    assert result["panels_offline"] == []
    assert result["freshness"] == FRESHNESS


async def test_placeholder_breakers_have_no_draw_even_with_stray_numbers(client):
    result = await data(client, "current_draw", panel="house panel")
    assert "Dryer" not in [c["name"] for c in result["circuits"]]
    assert code_of(await error(client, "current_draw", circuit="Dryer")) == "NOT_METERED"


async def test_current_draw_for_one_panel(client):
    result = await data(client, "current_draw", panel="BARN PANEL")
    assert "whole_home" not in result
    assert result["circuits"] == [{"panel": "Barn Panel", "name": "Well Pump", "watts": 640}]
    assert result["freshness"] == FRESHNESS


async def test_current_draw_for_one_circuit(client):
    result = await data(client, "current_draw", circuit="heat pump")
    assert result["circuits"] == [HEAT_PUMP]
    assert result["freshness"] == FRESHNESS


async def test_an_offline_panel_is_listed(cloud, client):
    cloud.hubs[1]["connected"] = False
    result = await data(client, "current_draw")
    assert result["panels_offline"] == ["Barn Panel"]
    assert (await data(client, "list_panels"))["panels"][1]["online"] is False
    one = await data(client, "current_draw", circuit="Well Pump")
    assert one["panels_offline"] == ["Barn Panel"]


async def test_no_grid_measurement_gives_no_whole_home_figure(cloud, client):
    for ct in cloud.cts[HOUSE_HUB]:
        if ct["usageType"] == "GRID_POWER":
            ct["usageType"] = "NOT_USED"
    result = await data(client, "current_draw")
    assert result["whole_home"]["watts"] is None
    assert "No panel has a whole-home measurement" in result["whole_home"]["reason"]
    panels = (await data(client, "list_panels"))["panels"]
    assert [p["measures_whole_home"] for p in panels] == [False, False]


async def test_two_grid_measurements_give_no_whole_home_figure(cloud, client):
    cloud.cts[BARN_HUB][0]["usageType"] = "GRID_POWER"
    result = await data(client, "current_draw")
    assert result["whole_home"]["watts"] is None
    assert "More than one" in result["whole_home"]["reason"]
    panels = (await data(client, "list_panels"))["panels"]
    assert [p["measures_whole_home"] for p in panels] == [True, True]


async def test_the_whole_home_is_not_the_sum_of_the_panels(cloud, client):
    # The sub-panel feed is measured too; only the grid measurement counts.
    result = await data(client, "current_draw")
    assert result["whole_home"]["watts"] == 2031


async def test_wrong_names_list_the_real_ones(client):
    text = await error(client, "current_draw", panel="Annex Panel")
    assert code_of(text) == "UNKNOWN_PANEL" and "Barn Panel, House Panel" in text
    text = await error(client, "current_draw", circuit="Oven")
    assert code_of(text) == "UNKNOWN_CIRCUIT"
    assert "Dryer, Heat Pump, Position 7, Water Heater, Well Pump" in text
    text = await error(client, "current_draw", panel="Barn Panel", circuit="Heat Pump")
    assert code_of(text) == "UNKNOWN_CIRCUIT" and "Well Pump." in text


async def test_a_circuit_name_in_two_panels_is_ambiguous_until_the_panel_is_named(cloud, client):
    cloud.breakers[BARN_HUB].append(
        breaker("b-21", "Heat Pump", "LB230-GST", 4, 2, 30, 100, 110, BARN_HUB)
    )
    text = await error(client, "current_draw", circuit="Heat Pump")
    assert code_of(text) == "AMBIGUOUS_NAME"
    assert "House Panel" in text and "Barn Panel" in text
    result = await data(client, "current_draw", panel="Barn Panel", circuit="heat pump")
    assert result["circuits"] == [
        {
            "panel": "Barn Panel",
            "name": "Heat Pump",
            "watts": 210,
            "legs_watts": [100, 110],
            "watts_note": TWO_POLE_NOTE,
        }
    ]


async def test_a_blank_name_is_an_invalid_argument(client):
    assert code_of(await error(client, "current_draw", panel="  ")) == "INVALID_ARGUMENT"
    assert code_of(await error(client, "list_devices", room="")) == "INVALID_ARGUMENT"


async def test_a_two_pole_circuit_reports_both_legs_and_an_unconfirmed_total(client):
    result = await data(client, "current_draw", panel="House Panel")
    heat_pump, water_heater = result["circuits"]
    assert heat_pump["watts"] == 3000
    assert heat_pump["legs_watts"] == [1510, 1490]
    assert "not confirmed" in heat_pump["watts_note"]
    assert "legs_watts" not in water_heater and "watts_note" not in water_heater


async def test_a_missing_leg_shows_as_no_figure_but_counts_as_zero(cloud, client):
    cloud.breakers[HOUSE_HUB][1]["power2"] = None
    result = await data(client, "current_draw", circuit="Heat Pump")
    (heat_pump,) = result["circuits"]
    assert heat_pump["watts"] == 1510 and heat_pump["legs_watts"] == [1510, None]


async def test_a_metered_circuit_with_no_reading_has_no_figure(cloud, client):
    water_heater = cloud.breakers[HOUSE_HUB][0]
    water_heater["power"] = water_heater["power2"] = None
    result = await data(client, "current_draw", circuit="Water Heater")
    (circuit,) = result["circuits"]
    assert circuit["watts"] is None
    assert "No draw has been reported" in circuit["watts_note"]
    everything = await data(client, "current_draw")
    assert everything["circuits"][-1]["name"] == "Water Heater"  # no figure sorts last
