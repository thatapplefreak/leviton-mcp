"""Usage and cost, through the `usage` tool."""

from datetime import date, timedelta

import pytest

from .cloud import (
    BARN_HUB,
    HOUSE_HUB,
    RATE,
    RESIDENCE_ID,
    TIME_ZONE,
    breaker,
    daily,
    energy,
    hourly,
)
from .conftest import NOW, code_of, data, error

TODAY = "2026-03-10"  # NOW in the home's zone
HOURS = [0.5 + 0.25 * h for h in range(24)]  # 0.5, 0.75, ... kWh


def days_before(count: int) -> list[str]:
    start = date(2026, 3, 10) - timedelta(days=count)
    return [(start + timedelta(days=i)).isoformat() for i in range(count)]


MONTHS = [f"2025-{m:02d}-01" for m in range(4, 13)] + [f"2026-{m:02d}-01" for m in (1, 2, 3)]


@pytest.fixture(autouse=True)
def answers(cloud):
    cloud.energy = {
        "Day": (200, energy(lambda s: hourly(TODAY, [round(v * s, 4) for v in HOURS]))),
        "Week": (200, energy(lambda s: daily(days_before(7), [10 * s] * 7, with_time=False))),
        "Month": (200, energy(lambda s: daily(days_before(30), [12 * s] * 30))),
        # The year view has been seen to arrive as whole numbers.
        "Year": (200, energy(lambda s: [
            {"x": i + 1, "timestamp": f"{m} 00:00:00.000000000", "energyConsumption": 0,
             "energyImport": 0, "total": int(300 * s), "totalCost": int(48 * s)}
            for i, m in enumerate(MONTHS)])),
    }  # fmt: skip


def energy_requests(cloud):
    return [s for s in cloud.sent if "EnergyConsumption" in s.path]


@pytest.mark.parametrize(
    ("view", "call", "date_parameter"),
    [
        ("day", "Day", "startDay"),
        ("7_days", "Week", "startDay"),
        ("30_days", "Month", "billingDayInMonth"),
        ("12_months", "Year", "billingDayInEndMonth"),
    ],
)
async def test_each_view_sends_its_own_request(cloud, client, view, call, date_parameter):
    await data(client, "usage", view=view)
    (sent,) = energy_requests(cloud)
    assert sent.path == f"/api/Residences/getAllEnergyConsumptionFor{call}"
    assert sent.query == {
        "id": str(RESIDENCE_ID),
        date_parameter: TODAY,
        "timezone": TIME_ZONE,
        "access_token": sent.query["access_token"],
    }


async def test_the_date_is_today_in_the_home_zone_not_utc(cloud, clock, client):
    clock.now = NOW.replace(day=11, hour=5)  # 05:00 UTC on the 11th is the 10th in Denver
    await data(client, "usage", view="7_days")
    assert energy_requests(cloud)[0].query["startDay"] == TODAY


async def test_the_day_view_stops_at_the_current_hour(client):
    result = await data(client, "usage", view="day")
    starts = [r["start"] for r in result["rows"]]
    assert starts[0] == "2026-03-10T00:00" and starts[-1] == "2026-03-10T15:00"  # 15:20 now
    assert len(starts) == 16
    assert result["total_kwh"] == round(sum(HOURS[:16]), 3)
    assert result["view"] == {
        "name": "day",
        "description": "Today by hour, up to this hour.",
    }
    assert result["time_zone"] == TIME_ZONE


async def test_the_whole_home_reads_the_top_level_totals(client):
    result = await data(client, "usage", view="7_days")
    assert result["covers"] == "whole_home"
    assert "panel" not in result and "circuit" not in result and "scope" not in result
    assert [r["start"] for r in result["rows"]] == days_before(7)
    assert result["rows"][0] == {"start": "2026-03-03", "kwh": 10.0, "cost": 1.6}
    assert result["total_kwh"] == 70.0
    assert result["total_cost"] == 11.2
    assert result["rate_per_kwh"] == RATE


async def test_a_panel_reads_that_panels_totals(client):
    result = await data(client, "usage", view="30_days", panel="barn panel")
    assert (result["covers"], result["panel"]) == ("panel", "Barn Panel")
    assert "circuit" not in result and "scope" not in result
    assert len(result["rows"]) == 30
    assert result["rows"][0] == {"start": days_before(30)[0], "kwh": 2.4, "cost": 0.38}
    assert result["total_kwh"] == 72.0


async def test_a_circuit_reads_the_breaker_by_position(client):
    result = await data(client, "usage", view="12_months", circuit="Water Heater")
    assert (result["covers"], result["panel"], result["circuit"]) == (
        "circuit",
        "House Panel",
        "Water Heater",
    )
    assert "scope" not in result
    assert [r["start"] for r in result["rows"]] == MONTHS
    assert result["rows"][0] == {"start": "2025-04-01", "kwh": 30.0, "cost": 4.0}
    assert result["total_kwh"] == 360.0 and result["total_cost"] == 48.0


async def test_rounding_is_three_places_for_kwh_and_cents_for_cost(cloud, client):
    rows = [
        {"x": 1, "timestamp": "2026-03-09", "total": 1.23456, "totalCost": 0.197531},
        {"x": 2, "timestamp": "2026-03-08", "total": 2.00049, "totalCost": 0.32009},
    ]
    cloud.energy["Week"] = (200, {"totals": rows})
    result = await data(client, "usage", view="7_days")
    assert [(r["kwh"], r["cost"]) for r in result["rows"]] == [(1.235, 0.2), (2.0, 0.32)]
    assert result["total_kwh"] == 3.235 and result["total_cost"] == 0.52


async def test_a_circuit_that_is_not_metered_has_no_figures(cloud, client):
    text = await error(client, "usage", view="day", circuit="dryer")
    assert text == (
        "[NOT_METERED] Circuit 'Dryer' is not metered, so it has no figures of its own. "
        "Nothing is estimated."
    )
    assert energy_requests(cloud) == []


async def test_a_duplicate_circuit_name_is_ambiguous_until_the_panel_is_named(cloud, client):
    cloud.breakers[BARN_HUB].append(
        breaker("b-21", "Water Heater", "LB120-DST", 2, 1, 20, 9, 0, BARN_HUB)
    )
    text = await error(client, "usage", view="day", circuit="Water Heater")
    assert code_of(text) == "AMBIGUOUS_NAME"
    assert "House Panel" in text and "Barn Panel" in text
    result = await data(client, "usage", view="7_days", panel="Barn Panel", circuit="water heater")
    assert result["panel"] == "Barn Panel"
    assert result["rows"][0]["kwh"] == 2.0  # Barn position 2


async def test_wrong_panel_and_circuit_names(client):
    assert code_of(await error(client, "usage", view="day", panel="Attic Panel")) == "UNKNOWN_PANEL"
    assert code_of(await error(client, "usage", view="day", circuit="Oven")) == "UNKNOWN_CIRCUIT"


async def test_a_missing_rate_gives_no_cost_figures(cloud, client):
    cloud.residences[0]["energyCost"] = 0
    result = await data(client, "usage", view="7_days")
    assert result["rate_per_kwh"] is None
    assert all(r["cost"] is None for r in result["rows"])
    assert result["total_cost"] is None
    assert "no cost figures" in result["cost_note"]
    assert result["total_kwh"] == 70.0


async def test_a_rate_that_is_absent_gives_no_cost_figures(cloud, client):
    del cloud.residences[0]["energyCost"]
    assert (await data(client, "usage", view="day"))["total_cost"] is None


@pytest.mark.parametrize("answer", [(501, None), (200, {}), (200, {"totals": []}), (200, [])])
async def test_an_empty_or_501_answer_is_no_data(cloud, client, answer):
    cloud.energy["Day"] = answer
    assert code_of(await error(client, "usage", view="day")) == "NO_DATA"


async def test_a_circuit_missing_from_the_answer_is_no_data(cloud, client):
    del cloud.energy["Week"][1][HOUSE_HUB]["residentialBreakers"]["3"]
    text = await error(client, "usage", view="7_days", circuit="Water Heater")
    assert text == "[NO_DATA] There are no usage figures for that panel or circuit."


async def test_an_answer_the_server_does_not_understand(cloud, client):
    cloud.energy["Day"] = (200, {"totals": [{"timestamp": "yesterday", "total": "lots"}]})
    assert code_of(await error(client, "usage", view="day")) == "SERVICE_UNAVAILABLE"


async def test_the_home_is_found_once_per_process(cloud, client):
    await data(client, "usage", view="day")
    await data(client, "usage", view="7_days")
    residence_reads = [s for s in cloud.sent if "residences" in s.path]
    assert len(residence_reads) == 1


async def test_whole_home_usage_needs_no_panel_reads(cloud, client):
    await data(client, "usage", view="day")
    assert not [s for s in cloud.sent if "IotWhems" in s.path or "iotWhems" in s.path]


async def test_late_in_the_evening_every_hour_of_the_day_is_kept(cloud, clock, client):
    clock.now = NOW.replace(hour=5, minute=59)  # 23:59 the day before in Denver
    cloud.energy["Day"] = (200, energy(lambda s: hourly("2026-03-09", HOURS)))
    result = await data(client, "usage", view="day")
    assert len(result["rows"]) == 24
    assert energy_requests(cloud)[0].query["startDay"] == "2026-03-09"


async def test_the_12_month_view_drops_months_after_this_one(cloud, client):
    # Whether the cloud gives the calendar year or the 12 months ending this month is not
    # confirmed. A calendar-year answer in March has months that have not started yet.
    calendar_year = [f"2026-{m:02d}-01" for m in range(1, 13)]
    cloud.energy["Year"] = (
        200,
        {"totals": [{"x": i + 1, "timestamp": f"{m} 00:00:00.000000000", "total": 0,
                     "totalCost": 0} for i, m in enumerate(calendar_year)]},
    )  # fmt: skip
    result = await data(client, "usage", view="12_months")
    assert [r["start"] for r in result["rows"]] == ["2026-01-01", "2026-02-01", "2026-03-01"]


async def test_the_12_month_view_is_described_as_unconfirmed(client):
    result = await data(client, "usage", view="12_months")
    assert "not confirmed" in result["view"]["description"]
    tools = {t.name: t for t in await client.list_tools()}
    assert "not confirmed" in str(tools["usage"].input_schema)
